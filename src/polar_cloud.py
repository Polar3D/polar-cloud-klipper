#!/usr/bin/env python3
"""
Polar Cloud Service for Klipper
Connects printers to the Polar Cloud via Socket.IO

This version uses the synchronous Socket.IO client for maximum compatibility,
including Creality K1/K1C/K1 Max which cannot install aiohttp.
"""

import glob
import json
import logging
import logging.handlers
import os
import re
import subprocess
import uuid
import hashlib
import base64
from datetime import datetime
import configparser
import time
import requests
import io
import socket
import signal
import threading
from urllib.parse import urlsplit, urlunsplit

# Try to import cryptography (preferred), fall back to rsa (pure Python)
try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa as crypto_rsa, padding
    from cryptography.hazmat.backends import default_backend
    HAS_CRYPTOGRAPHY = True
except ImportError:
    HAS_CRYPTOGRAPHY = False
    try:
        import rsa as pyrsa
        HAS_RSA = True
    except ImportError:
        HAS_RSA = False
        print("WARNING: Neither cryptography nor rsa package available - authentication will fail")

# Import socketio - use sync client for universal compatibility
import socketio

# Import websocket for Moonraker agent connection
try:
    import websocket
    HAS_WEBSOCKET = True
except ImportError:
    HAS_WEBSOCKET = False
    print("WARNING: websocket-client not available - will use HTTP fallback for Moonraker")

import queue
from collections import OrderedDict
from random import randrange

# Optional PIL import for image processing
try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False
    print("PIL not available - webcam features disabled")


def get_printer_data_path():
    """Get the printer_data path, handling various printer installations."""
    # Creality K1 series uses /usr/data/printer_data
    if os.path.exists('/usr/data/printer_data'):
        return '/usr/data/printer_data'
    # Anycubic Kobra S1 (Rinkhals) uses /userdata/app/gk/printer_data
    if os.path.exists('/userdata/app/gk/printer_data'):
        return '/userdata/app/gk/printer_data'
    # Standard installation uses ~/printer_data
    return os.path.expanduser('~/printer_data')


PRINTER_DATA_PATH = get_printer_data_path()

# Stock Creality K1-series firmware records the printer model here
# (device_info.model_str, e.g. "K1C").
CREALITY_SYSTEM_CONFIG = '/usr/data/creality/userdata/config/system_config.json'

# Creality model_str (normalized: upper case, no spaces/dashes/underscores)
# -> Polar Cloud printer make name. Names must match the server's
# printerMakes list (https://polar3d.com/api/v1/printer_makes).
CREALITY_PRINTER_MAKES = {
    'K1': 'Creality K1',
    'K1C': 'Creality K1C',
    'K1MAX': 'Creality K1 Max',
    'K1SE': 'Creality K1 SE',
}

# Creality K1-series camera stack (see PolarCloudService.ensure_mjpg_stream).
MJPG_STREAMER = '/usr/bin/mjpg_streamer'
MJPG_MEMFD_PLUGIN = '/usr/lib/mjpg-streamer/input_memfd.so'
MJPG_WWW = '/usr/share/mjpg-streamer/www'
MJPG_PORT = 8080

# Moonraker webcam service names that do not serve HTTP MJPEG.
_NON_MJPEG_SERVICES = ('webrtc', 'hls', 'rtsp', 'janus', 'go2rtc', 'mediamtx')


def _is_routable_lan_ip(ip):
    """Return True if ip looks like a usable non-loopback address for camUrl."""
    if not ip:
        return False
    ip = ip.strip()
    return bool(ip) and not ip.startswith('127.') and ip != '0.0.0.0'


def normalize_stream_url(raw_url, local_ip):
    """Convert a Moonraker/config webcam URL into a LAN-reachable HTTP(S) URL.

    Relative paths (e.g. ``/webcam/?action=stream``) and loopback hosts
    (``localhost``, ``127.0.0.1``, ``::1``, ``0.0.0.0``) are rewritten to use
    ``local_ip``. Non-HTTP(S) URLs (such as ``rtsp://`` or ``ws://``) return
    ``None``.
    """
    if not raw_url or not _is_routable_lan_ip(local_ip):
        return None
    raw = raw_url.strip()
    if not raw:
        return None

    local_ip = local_ip.strip()
    if raw.startswith('//'):
        raw = 'http:' + raw

    parsed = urlsplit(raw)
    if not parsed.scheme:
        path = raw if raw.startswith('/') else '/' + raw
        return f"http://{local_ip}{path}"

    scheme = parsed.scheme.lower()
    if scheme not in ('http', 'https'):
        return None

    host = parsed.hostname
    if not host:
        return None

    if host.lower() in ('localhost', '127.0.0.1', '::1', '0.0.0.0'):
        netloc = f"{local_ip}:{parsed.port}" if parsed.port else local_ip
        return urlunsplit((scheme, netloc, parsed.path, parsed.query, ''))

    return urlunsplit((scheme, parsed.netloc, parsed.path, parsed.query, ''))


def _extract_mjpeg_stream_url(webcam):
    """Return raw MJPEG stream URL from a Moonraker/frontend webcam dict, or None."""
    if not isinstance(webcam, dict):
        return None
    if webcam.get('enabled') is False:
        return None
    service = str(webcam.get('service') or webcam.get('type') or '').strip().lower()
    if any(service.startswith(prefix) for prefix in _NON_MJPEG_SERVICES):
        return None
    stream_url = str(
        webcam.get('stream_url') or webcam.get('urlStream') or ''
    ).strip()
    if not stream_url:
        return None
    if 'webrtc' in stream_url.lower():
        return None
    return stream_url

# printer_type values that mean "not chosen yet" (the config template default),
# which auto-detection is allowed to replace.
PLACEHOLDER_PRINTER_TYPES = ('', 'cartesian')


def detect_printer_make():
    """Return the Polar Cloud make name for this printer, or None if unknown."""
    try:
        with open(CREALITY_SYSTEM_CONFIG) as f:
            model_str = json.load(f).get('device_info', {}).get('model_str') or ''
    except (OSError, ValueError, AttributeError):
        return None
    key = ''.join(c for c in model_str.upper() if c.isalnum())
    return CREALITY_PRINTER_MAKES.get(key)


# --- Patch: Set logging level based on config verbose flag ---
def get_verbose_flag(config_file=None):
    if config_file is None:
        config_file = os.path.join(PRINTER_DATA_PATH, 'config/polar_cloud.conf')
    import configparser
    config = configparser.ConfigParser()
    if os.path.exists(config_file):
        config.read(config_file)
        verbose = config.get('polar_cloud', 'verbose', fallback='false').lower()
        return verbose in ('1', 'true', 'yes', 'on')
    return False

_verbose = get_verbose_flag()
_log_level = logging.DEBUG if _verbose else logging.INFO

# Set up logger with explicit handler management to avoid duplicates
logger = logging.getLogger('polar_cloud')
logger.setLevel(_log_level)
logger.propagate = False  # Prevent duplicate logging from root logger

# Only add handlers if they haven't been added yet
if not logger.handlers:
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')

    # Rotate the log so it can't grow without bound (previously seen at 300+ MB).
    # 5 MB per file x 3 backups = 20 MB max on disk.
    file_handler = logging.handlers.RotatingFileHandler(
        os.path.join(PRINTER_DATA_PATH, 'logs/polar_cloud.log'),
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    # Note: We don't add a StreamHandler because the service script already
    # redirects stdout to the log file, which would cause duplicate entries


class MoonrakerConnection:
    """WebSocket connection to Moonraker as an agent.

    This replaces HTTP polling with a persistent WebSocket connection,
    allowing real-time updates and agent identification.
    """

    def __init__(self, moonraker_url="http://localhost:7125", on_event=None, version="1.0.0"):
        self.moonraker_url = moonraker_url
        self.ws_url = moonraker_url.replace('http://', 'ws://').replace('https://', 'wss://') + '/websocket'
        self.on_event = on_event or (lambda event, data: None)
        self.version = version

        self.ws = None
        self.ws_thread = None
        self.message_queue = queue.Queue(maxsize=32)
        self.request_callbacks = OrderedDict()
        self.request_callbacks_lock = threading.RLock()
        self.remote_method_handlers = {}

        self.connected = False
        self.klippy_ready = threading.Event()
        self.shutdown = False
        self._stop_event = threading.Event()
        self.reconnect_delay = 1
        self.max_reconnect_delay = 30

        # Outage tracking. While Moonraker stays unreachable, per-attempt
        # errors are logged at debug level and a summary is logged every
        # outage_log_interval seconds, so a long outage can't flood the log.
        self.down_since = time.time()  # None while connected
        self._opened = False           # current attempt reached _on_open
        self.failed_attempts = 0
        self._last_outage_log = 0.0
        self.outage_log_interval = 600

        # Cached printer state from subscriptions
        self.printer_state = {}
        self.printer_state_lock = threading.RLock()

    def start(self):
        """Start the WebSocket connection in a background thread."""
        if not HAS_WEBSOCKET:
            logger.warning("websocket-client not available, cannot start MoonrakerConnection")
            return False

        self.shutdown = False
        self._stop_event.clear()
        self.ws_thread = threading.Thread(target=self._connection_loop, daemon=True)
        self.ws_thread.start()
        return True

    def stop(self):
        """Stop the WebSocket connection."""
        self.shutdown = True
        self._stop_event.set()
        self.klippy_ready.clear()
        if self.ws:
            try:
                self.ws.close()
            except Exception:
                pass
        if self.ws_thread:
            self.ws_thread.join(timeout=5)

    def _connection_loop(self):
        """Main connection loop with automatic reconnection."""
        while not self.shutdown:
            self._opened = False
            try:
                self._connect()
            except Exception as e:
                self._log_attempt(logging.ERROR, f"Moonraker WebSocket error: {e}")

            if self.shutdown:
                break

            if self._opened:
                self.failed_attempts = 0
            else:
                self.failed_attempts += 1
                self._log_outage()

            self._log_attempt(logging.INFO, f"Reconnecting to Moonraker in {self.reconnect_delay}s...")
            self._stop_event.wait(self.reconnect_delay)
            self.reconnect_delay = min(self.reconnect_delay * 2, self.max_reconnect_delay)

    def _in_outage(self):
        """True once an attempt has failed without connecting."""
        return self.failed_attempts > 0

    def _log_attempt(self, level, msg):
        """Log a per-attempt message, demoted to debug during an outage."""
        logger.log(logging.DEBUG if self._in_outage() else level, msg)

    def _log_outage(self):
        """Log the start of an outage, then a periodic summary while it lasts."""
        now = time.time()
        down_for = int(now - (self.down_since or now))
        if self.failed_attempts == 1:
            self._last_outage_log = now
            logger.warning(
                f"Cannot reach Moonraker at {self.moonraker_url}; retrying every "
                f"{self.max_reconnect_delay}s. Polar Cloud cannot see or control the "
                "printer until Moonraker is running (check moonraker.log)."
            )
        elif now - self._last_outage_log >= self.outage_log_interval:
            self._last_outage_log = now
            logger.warning(
                f"Moonraker still unreachable after {self.failed_attempts} attempts "
                f"({down_for // 60} min)"
            )

    def _connect(self):
        """Establish WebSocket connection to Moonraker."""
        self._log_attempt(logging.INFO, f"Connecting to Moonraker WebSocket at {self.ws_url}")

        self.ws = websocket.WebSocketApp(
            self.ws_url,
            on_open=self._on_open,
            on_message=self._on_message,
            on_error=self._on_error,
            on_close=self._on_close
        )

        # Run WebSocket (blocks until closed)
        self.ws.run_forever()

    def _on_open(self, ws):
        """Handle WebSocket connection opened."""
        if self._in_outage():
            down_for = int(time.time() - (self.down_since or time.time()))
            logger.info(f"Moonraker reachable again after {down_for // 60} min "
                        f"({self.failed_attempts} failed attempts)")
        logger.info("Moonraker WebSocket connected")
        self._opened = True
        self.connected = True
        self.down_since = None
        self.failed_attempts = 0
        self.reconnect_delay = 1  # Reset reconnect delay on successful connection

        # Start message sender thread
        threading.Thread(target=self._message_sender_loop, daemon=True).start()

        # Wait for Klippy to be ready, then identify as agent
        threading.Thread(target=self._initialize_connection, daemon=True).start()

    def _on_message(self, ws, message):
        """Handle incoming WebSocket message.

        A WebSocket message from Moonraker is one of three JSON-RPC shapes:

          * Response: has ``id`` and (``result`` or ``error``); no ``method``.
            Pop the matching callback we recorded when the outbound request was
            sent.
          * Request: has both ``id`` and ``method``. The peer (typically a
            web client invoking us via ``server.extensions.request``) expects
            a JSON-RPC reply with the same ``id``.
          * Notification: has ``method`` but no ``id``. Fire-and-forget; used
            by Moonraker for ``notify_*`` events.

        Note that the legacy logic of "any message with an id is a response"
        is wrong: requests carry an id too, and treating them as responses
        silently swallowed every frontend invocation.
        """
        try:
            data = json.loads(message)

            req_id = data.get('id')
            method = data.get('method')
            params = data.get('params', {})

            # JSON-RPC response: id present, no method.
            if req_id is not None and method is None:
                with self.request_callbacks_lock:
                    callback = self.request_callbacks.pop(req_id, None)
                if callback:
                    try:
                        callback(data)
                    except Exception as e:
                        logger.error(f"Error in request callback: {e}")
                return

            # JSON-RPC request: id and method both present. The caller wants
            # a response, so dispatch a handler and reply with the same id.
            if req_id is not None and method is not None:
                handler = self.remote_method_handlers.get(method)
                if handler is None:
                    self._send_response(req_id, error={
                        'code': -32601,
                        'message': f"Method not found: {method}"
                    })
                    return
                try:
                    result = handler(params)
                except Exception as e:
                    logger.exception(f"Error in remote method handler {method}")
                    self._send_response(req_id, error={
                        'code': -32000,
                        'message': str(e)
                    })
                    return
                self._send_response(req_id, result=result)
                return

            # JSON-RPC notification path (method present, no id).
            if method is None:
                logger.warning(f"Received WebSocket message with neither method nor id: {data}")
                return

            # Handle Moonraker notifications
            if method == 'notify_klippy_ready':
                logger.info("Klippy is ready")
                self.klippy_ready.set()
                self._subscribe_to_printer_objects()
                self.on_event('klippy_ready', {})

            elif method == 'notify_klippy_shutdown':
                logger.warning("Klippy has shut down")
                self.klippy_ready.clear()
                self.on_event('klippy_shutdown', {})

            elif method == 'notify_klippy_disconnected':
                logger.warning("Klippy disconnected")
                self.klippy_ready.clear()
                self.on_event('klippy_disconnected', {})

            elif method == 'notify_status_update':
                # Real-time printer status updates
                if params:
                    status = params[0] if isinstance(params, list) else params
                    with self.printer_state_lock:
                        self._merge_status(status)
                    self.on_event('status_update', status)

            else:
                # Pass unhandled notifications to event handler
                self.on_event('notification', {'method': method, 'params': params})

        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON from Moonraker: {e}")
        except Exception as e:
            logger.error(f"Error handling Moonraker message: {e}")

    def _send_response(self, req_id, result=None, error=None):
        """Send a JSON-RPC response back over the WebSocket.

        Used to reply to incoming requests dispatched from
        ``_on_message``. Exactly one of ``result`` / ``error`` should be set;
        if both are None, an empty result is sent (which is a valid JSON-RPC
        response).
        """
        response = {'jsonrpc': '2.0', 'id': req_id}
        if error is not None:
            response['error'] = error
        else:
            response['result'] = result
        try:
            self.message_queue.put_nowait(response)
        except queue.Full:
            logger.warning(f"Moonraker message queue full, dropping response for id {req_id}")

    def _on_error(self, ws, error):
        """Handle WebSocket error."""
        self._log_attempt(logging.ERROR, f"Moonraker WebSocket error: {error}")
        self._mark_down()

    def _on_close(self, ws, close_status_code, close_msg):
        """Handle WebSocket connection closed."""
        self._log_attempt(logging.WARNING, f"Moonraker WebSocket closed: {close_status_code} - {close_msg}")
        self._mark_down()
        self.klippy_ready.clear()

    def _mark_down(self):
        self.connected = False
        if self.down_since is None:
            self.down_since = time.time()

    def _message_sender_loop(self):
        """Send queued messages to Moonraker."""
        while self.connected and not self.shutdown:
            try:
                message = self.message_queue.get(timeout=1)
                if self.ws and self.connected:
                    self.ws.send(json.dumps(message))
            except queue.Empty:
                continue
            except Exception as e:
                logger.error(f"Error sending message to Moonraker: {e}")

    def _initialize_connection(self):
        """Initialize connection after WebSocket is open.

        Identify as an agent right away: the web UI reaches us through
        Moonraker's agent API, and users need it to register while Klipper is
        still in error (no printer.cfg, MCU not flashed yet). Printer objects
        are subscribed once Klippy is ready, now or whenever
        notify_klippy_ready arrives.
        """
        self._identify_as_agent()

        def on_server_info(data):
            result = data.get('result', {})
            klippy_state = result.get('klippy_state', 'disconnected')
            if klippy_state == 'ready':
                logger.info("Klippy already ready")
                self.klippy_ready.set()
                self._subscribe_to_printer_objects()
            else:
                logger.info(f"Klippy state: {klippy_state}, waiting for ready...")

        self.send_request('server.info', callback=on_server_info)

    def _identify_as_agent(self):
        """Identify this connection as a Polar Cloud agent."""
        params = {
            'client_name': 'polar_cloud',
            'version': self.version,
            'type': 'agent',
            'url': 'https://github.com/Polar3D/polar-cloud-klipper'
        }

        def on_identify(data):
            if 'error' in data:
                logger.error(f"Agent identification failed: {data['error']}")
            else:
                logger.info("Identified as Polar Cloud agent")
                self.on_event('moonraker_ready', {})

        self.send_request('server.connection.identify', params=params, callback=on_identify)

    def _subscribe_to_printer_objects(self):
        """Subscribe to printer objects for real-time status updates."""
        objects = {
            'print_stats': None,
            'heater_bed': None,
            'extruder': None,
            'toolhead': None,
            'virtual_sdcard': None,
            'webhooks': None,
        }

        def on_subscribe(data):
            if 'error' in data:
                logger.error(f"Subscription failed: {data['error']}")
            else:
                # Store initial state
                result = data.get('result', {}).get('status', {})
                with self.printer_state_lock:
                    self._merge_status(result)
                logger.info("Subscribed to printer objects")

        self.send_request('printer.objects.subscribe', params={'objects': objects}, callback=on_subscribe)

    def _merge_status(self, status):
        """Merge status update into cached printer state."""
        for key, value in status.items():
            if key not in self.printer_state:
                self.printer_state[key] = {}
            if isinstance(value, dict):
                self.printer_state[key].update(value)
            else:
                self.printer_state[key] = value

    def send_request(self, method, params=None, callback=None):
        """Send a JSON-RPC request to Moonraker."""
        req_id = randrange(100000)
        request = {
            'jsonrpc': '2.0',
            'method': method,
            'id': req_id
        }
        if params:
            request['params'] = params

        if callback:
            with self.request_callbacks_lock:
                # Limit callback queue size
                if len(self.request_callbacks) > 100:
                    self.request_callbacks.popitem(last=False)
                self.request_callbacks[req_id] = callback

        try:
            self.message_queue.put_nowait(request)
        except queue.Full:
            logger.warning("Moonraker message queue full")
            if callback:
                with self.request_callbacks_lock:
                    self.request_callbacks.pop(req_id, None)

    def send_request_sync(self, method, params=None, timeout=5):
        """Send a JSON-RPC request and wait for response synchronously."""
        result = {'response': None, 'event': threading.Event()}

        def on_response(data):
            result['response'] = data
            result['event'].set()

        self.send_request(method, params, callback=on_response)

        if result['event'].wait(timeout=timeout):
            return result['response']
        else:
            logger.warning(f"Timeout waiting for response to {method}")
            return None

    def get_printer_state(self):
        """Get cached printer state."""
        with self.printer_state_lock:
            return self.printer_state.copy()

    def register_remote_method(self, method_name, handler):
        """Register a handler that incoming JSON-RPC requests can invoke.

        Web clients reach these methods via Moonraker's
        ``server.extensions.request`` endpoint, e.g.::

            POST /server/jsonrpc
            {
              "jsonrpc": "2.0",
              "method": "server.extensions.request",
              "params": {"agent": "polar_cloud", "method": <method_name>,
                         "arguments": <params>},
              "id": ...
            }

        Moonraker forwards that to this agent as a JSON-RPC request over the
        WebSocket; ``_on_message`` dispatches it to the registered handler and
        replies with the handler's return value (or an error).

        Note: we deliberately do *not* call ``connection.register_remote_method``
        here. That endpoint registers a method as Klippy-bridged (one-way,
        Klippy -> agent) via ``klippy_connection.register_method_from_agent``,
        which is the wrong path for frontend-callable request/response methods.
        Pre-registration is not required for ``server.extensions.request`` —
        Moonraker just dispatches whatever method name arrives to the agent's
        WebSocket connection.
        """
        self.remote_method_handlers[method_name] = handler
        logger.info(f"Registered remote method: {method_name}")


class PolarCloudService:
    # Polar Cloud status constants (as integers)
    PSTATE_IDLE = 0
    PSTATE_SERIAL = 1         # Printing a local print over serial
    PSTATE_PREPARING = 2      # Preparing a cloud print (slicing)
    PSTATE_PRINTING = 3       # Printing a cloud print
    PSTATE_PAUSED = 4
    PSTATE_POSTPROCESSING = 5 # Performing post-print operations
    PSTATE_CANCELLING = 6     # Canceling a print originated from the cloud
    PSTATE_COMPLETE = 7       # Completed a print originated from the cloud
    PSTATE_UPDATING = 8       # Busy updating OctoPrint and/or plugins
    PSTATE_COLDPAUSED = 9
    PSTATE_CHANGINGFILAMENT = 10
    PSTATE_TCPIP = 11         # Printing a local print over TCP/IP
    PSTATE_ERROR = 12
    PSTATE_OFFLINE = 13

    def __init__(self, config_file=None):
        if config_file is None:
            config_file = os.path.join(PRINTER_DATA_PATH, 'config/polar_cloud.conf')
        self.config_file = config_file
        self.config = configparser.ConfigParser()

        self.sio = self._new_socketio_client()

        self.connected = False
        self.running = True
        self.serial_number = None
        self.private_key = None
        self.public_key = None
        self.challenge = None
        self.hello_sent = False
        # Authentication state, distinct from hello_sent (which only means the
        # hello was emitted). authenticated is True only once the server returns
        # a successful helloResponse. A watchdog uses _auth_deadline to force a
        # reconnect if the handshake never completes (e.g. the cloud drops the
        # response during an outage), instead of sitting connected-but-idle.
        self.authenticated = False
        self._auth_deadline = None
        self._sio_mismatch_since = None  # When self.connected disagreed with sio.connected
        self.hello_timeout = 30  # seconds to complete the hello handshake
        self.status_interval = 5  # Send status every 5 seconds
        self.moonraker_url = "http://localhost:7125"
        self.last_status = None
        self._last_sent_status = None      # Last payload actually emitted
        self._last_sent_time = 0.0         # time.time() of last actual emit
        self._max_status_silence = 60      # Heartbeat: force-send every 60s
        self._temp_change_threshold = 1.0  # Ignore temp changes < 1°C
        self.disconnect_on_register = True
        self.disconnect_on_unregister = False
        self.status_file = os.path.join(PRINTER_DATA_PATH, 'logs/polar_cloud_status.json')

        # Image upload functionality
        self.upload_urls = {}
        self.upload_url_received_time = {}
        self.upload_url_job_id = {}  # Track which job_id each upload URL was requested for
        self.last_image_upload = {}
        self.image_upload_intervals = {
            'idle': 60,
            'printing': 10
        }
        self.current_job_id = None
        self.is_printing_cloud_job = False

        # Job progress tracking
        self.job_start_time = None
        self.job_file_size = 0
        self.job_bytes_read = 0
        self.job_filament_used = 0

        # Job metadata URLs
        self.current_stl_file = None
        self.current_config_file = None

        # Job state tracking
        self.job_is_cancelling = False
        self.job_is_preparing = False

        # Version tracking
        self.running_version = self.get_current_version()
        self.latest_version = None
        self.last_version_check = 0
        self.last_version_report = 0
        self.current_status_override = None

        # Error tracking
        self.last_error = None
        self.last_error_time = None
        self._cloud_down_since = time.time()  # None while connected to Polar Cloud
        self._klippy_down_since = None  # Set while Klipper is in error/startup/disconnected
        self._klippy_down_message = ""
        self._last_status_file_write = 0.0
        self._last_stream_check = 0.0
        self._warned_no_resizer = False
        # Set on shutdown; loops wait on it instead of sleeping so they exit at once.
        self._stop_event = threading.Event()

        # Auto-reset tracking for stuck cancelled/complete states
        self._stuck_state_detected_time = None
        self._stuck_state_timeout = 10  # seconds before auto-reset

        # Status loop thread
        self._status_thread = None
        self._status_thread_running = False

        # Moonraker WebSocket connection (replaces HTTP polling)
        self.moonraker_conn = None
        self._use_websocket = HAS_WEBSOCKET  # Can be disabled for fallback

        # Load configuration
        self.load_config()

        # Restore job state if service was restarted during a print
        self.restore_job_state()

        # Generate or load keys
        self.ensure_keys()

        # Set up Socket.IO event handlers
        self.setup_socketio_handlers()

        # Initialize Moonraker WebSocket connection
        self._init_moonraker_connection()

    def _init_moonraker_connection(self):
        """Initialize the Moonraker WebSocket connection."""
        if not self._use_websocket:
            logger.info("WebSocket disabled, using HTTP fallback for Moonraker")
            return

        self.moonraker_conn = MoonrakerConnection(
            moonraker_url=self.moonraker_url,
            on_event=self._handle_moonraker_event,
            version=self.running_version
        )

        # Start the connection
        if self.moonraker_conn.start():
            logger.info("Moonraker WebSocket connection started")
        else:
            logger.warning("Failed to start Moonraker WebSocket, using HTTP fallback")
            self._use_websocket = False
            self.moonraker_conn = None

    def _handle_moonraker_event(self, event, data):
        """Handle events from the Moonraker WebSocket connection."""
        if event == 'moonraker_ready':
            logger.info("Moonraker connection fully initialized")
            # Register extension methods for frontend communication
            self._register_extension_methods()

        elif event == 'status_update':
            # Real-time printer status updates - can be used to optimize polling
            pass

        elif event == 'klippy_ready':
            logger.info("Klippy ready event received")

        elif event == 'klippy_shutdown':
            logger.warning("Klippy shutdown event received")

        elif event == 'klippy_disconnected':
            logger.warning("Klippy disconnected event received")

    def _register_extension_methods(self):
        """Register extension methods that frontends can call via Moonraker."""
        if not self.moonraker_conn:
            return

        # Register each method with Moonraker
        methods = [
            ('polar_cloud_status', self._ext_handle_status),
            ('polar_cloud_register', self._ext_handle_register),
            ('polar_cloud_unregister', self._ext_handle_unregister),
            ('polar_cloud_config', self._ext_handle_config),
            ('polar_cloud_export_logs', self._ext_handle_export_logs),
            ('polar_cloud_update', self._ext_handle_update),
        ]

        for method_name, handler in methods:
            self.moonraker_conn.register_remote_method(method_name, handler)

    def _ext_handle_status(self, params):
        """Handle status request from frontend via extension method."""
        try:
            return {
                "service_status": "active",
                "connected": self.connected,
                "authenticated": self.authenticated,
                "registered": bool(self.serial_number),
                "serial_number": self.serial_number or "",
                "username": self.config.get('polar_cloud', 'username', fallback=''),
                "machine_type": self.config.get('polar_cloud', 'machine_type', fallback='Cartesian'),
                "printer_type": self.config.get('polar_cloud', 'printer_type', fallback='Cartesian'),
                "manufacturer": self.config.get('polar_cloud', 'manufacturer', fallback='kl'),
                "last_update": "",
                "webcam_enabled": self.config.get('polar_cloud', 'webcam_enabled', fallback='true').lower() == 'true',
                "version_info": {
                    "running_version": self.running_version,
                    "latest_version": self.latest_version
                },
                "last_error": self.last_error,
                "last_error_time": self.last_error_time,
                "problems": self.get_problems()
            }
        except Exception as e:
            logger.error(f"Error handling status extension method: {e}")
            return {"error": str(e)}

    def _ext_handle_register(self, params):
        """Handle registration request from frontend via extension method."""
        try:
            username = params.get('username', '')
            pin = params.get('pin', '')
            machine_type = params.get('machine_type', 'Cartesian')
            printer_type = params.get('printer_type', 'Cartesian')
            manufacturer = params.get('manufacturer', 'generic')

            if not username or not pin:
                return {"error": "Username and PIN are required"}

            # Update config
            if 'polar_cloud' not in self.config:
                self.config['polar_cloud'] = {}
            self.config['polar_cloud']['username'] = username
            self.config['polar_cloud']['pin'] = pin
            self.config['polar_cloud']['machine_type'] = machine_type
            self.config['polar_cloud']['printer_type'] = printer_type
            self.config['polar_cloud']['manufacturer'] = manufacturer
            self.save_config()

            # Trigger reconnection to register with new credentials
            if self.sio.connected:
                self.sio.disconnect()

            return {"success": True, "message": "Registration initiated"}

        except Exception as e:
            logger.error(f"Error handling register extension method: {e}")
            return {"error": str(e)}

    def _ext_handle_unregister(self, params):
        """Handle unregistration request from frontend via extension method."""
        try:
            # Clear registration data
            if 'polar_cloud' not in self.config:
                self.config['polar_cloud'] = {}
            self.config['polar_cloud']['username'] = ''
            self.config['polar_cloud']['pin'] = ''
            self.config['polar_cloud']['serial_number'] = ''
            self.save_config()

            # Clear in-memory state
            self.serial_number = None
            self.hello_sent = False

            # Disconnect
            if self.sio.connected:
                self.sio.disconnect()

            return {"success": True, "message": "Unregistered successfully"}

        except Exception as e:
            logger.error(f"Error handling unregister extension method: {e}")
            return {"error": str(e)}

    def _ext_handle_config(self, params):
        """Handle config get/set from frontend via extension method."""
        try:
            action = params.get('action', 'get')

            if action == 'get':
                return {
                    "server_url": self.config.get('polar_cloud', 'server_url', fallback='https://printer4.polar3d.com'),
                    "username": self.config.get('polar_cloud', 'username', fallback=''),
                    "machine_type": self.config.get('polar_cloud', 'machine_type', fallback='Cartesian'),
                    "printer_type": self.config.get('polar_cloud', 'printer_type', fallback='Cartesian'),
                    "manufacturer": self.config.get('polar_cloud', 'manufacturer', fallback='kl'),
                    "max_image_size": self.config.get('polar_cloud', 'max_image_size', fallback='150000'),
                    "verbose": self.config.get('polar_cloud', 'verbose', fallback='false'),
                    "serial_number": self.config.get('polar_cloud', 'serial_number', fallback='')
                }
            else:
                # Update configuration
                if 'polar_cloud' not in self.config:
                    self.config['polar_cloud'] = {}

                for key in ['server_url', 'machine_type', 'printer_type', 'manufacturer', 'max_image_size', 'verbose']:
                    if key in params:
                        self.config['polar_cloud'][key] = str(params[key])

                self.save_config()
                return {"success": True, "message": "Configuration updated"}

        except Exception as e:
            logger.error(f"Error handling config extension method: {e}")
            return {"error": str(e)}

    def _ext_handle_export_logs(self, params):
        """Handle log export request from frontend via extension method."""
        try:
            import datetime
            import socket as sock

            timestamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            hostname = sock.gethostname()

            logs = []
            logs.append("=" * 60)
            logs.append("POLAR CLOUD DIAGNOSTIC LOGS")
            logs.append(f"Generated: {datetime.datetime.now().isoformat()}")
            logs.append(f"Hostname: {hostname}")
            logs.append("=" * 60)
            logs.append("")

            # Service status
            logs.append("=== SERVICE STATUS ===")
            logs.append(f"Connected to Polar Cloud: {self.connected}")
            logs.append(f"Authenticated: {self.hello_sent}")
            logs.append(f"Serial Number: {self.serial_number or 'Not registered'}")
            logs.append(f"Running Version: {self.running_version}")
            logs.append("")

            # Configuration
            logs.append("=== CONFIGURATION ===")
            logs.append(f"Server URL: {self.config.get('polar_cloud', 'server_url', fallback='')}")
            logs.append(f"Username: {self.config.get('polar_cloud', 'username', fallback='')}")
            logs.append(f"Machine Type: {self.config.get('polar_cloud', 'machine_type', fallback='')}")
            logs.append("")

            # Recent log entries
            logs.append("=== RECENT LOG ENTRIES ===")
            log_file = os.path.join(PRINTER_DATA_PATH, 'logs/polar_cloud.log')
            try:
                if os.path.exists(log_file):
                    with open(log_file, 'r') as f:
                        lines = f.readlines()
                        for line in lines[-100:]:
                            logs.append(line.rstrip())
            except Exception as e:
                logs.append(f"Error reading log file: {e}")

            logs.append("")
            logs.append("=" * 60)
            logs.append("END OF DIAGNOSTIC LOGS")
            logs.append("=" * 60)

            log_content = '\n'.join(logs)
            filename = f"polar_cloud_logs_{hostname}_{timestamp}.txt"

            return {
                'logs': log_content,
                'filename': filename,
                'content_type': 'text/plain'
            }

        except Exception as e:
            logger.error(f"Error handling export_logs extension method: {e}")
            return {"error": str(e)}

    def _ext_handle_update(self, params):
        """Handle update request from frontend via extension method."""
        try:
            # Trigger the existing update command
            # Run in background thread to not block the response
            import threading

            def do_update():
                self.execute_update_command()

            update_thread = threading.Thread(target=do_update, daemon=True)
            update_thread.start()

            return {"success": True, "message": "Update initiated"}

        except Exception as e:
            logger.error(f"Error handling update extension method: {e}")
            return {"error": str(e)}

    @staticmethod
    def _new_socketio_client():
        # Use synchronous Socket.IO client for universal compatibility
        return socketio.Client(
            reconnection=True,
            reconnection_attempts=0,  # Unlimited attempts
            reconnection_delay=1,
            reconnection_delay_max=30
        )

    def _replace_socketio_client(self):
        """Throw away a wedged Socket.IO client and start over with a fresh one.

        After a Wi-Fi drop, sio.disconnect() can return without doing anything
        (Engine.IO is no longer 'connected'), leaving sio.connected stuck at
        True with no socket underneath. Nothing ever clears that flag, so the
        HQ K1C sat offline and silent until restarted.
        """
        old = self.sio
        try:
            # Keep the old client's reconnect task from coming back to life and
            # firing our handlers alongside the new client.
            old.reconnection = False
            abort = getattr(old, '_reconnect_abort', None)
            if abort is not None:
                abort.set()
            old.eio.disconnect(abort=True)
        except Exception as e:
            logger.debug(f"Error tearing down old Socket.IO client: {e}")
        self.sio = self._new_socketio_client()
        self.setup_socketio_handlers()

    def setup_socketio_handlers(self):
        """Set up Socket.IO event handlers"""

        @self.sio.event
        def connect():
            logger.info("Connected to Polar Cloud Socket.IO server")
            self.connected = True
            self._cloud_down_since = None
            self.hello_sent = False
            self.authenticated = False
            # Arm the handshake watchdog: welcome -> hello -> helloResponse must
            # complete within hello_timeout, otherwise run() forces a reconnect.
            self._auth_deadline = time.time() + self.hello_timeout
            # Don't clear challenge here - it may arrive before connect event completes
            # self.challenge = None
            self.write_status_file()

        @self.sio.event
        def disconnect():
            logger.warning("Disconnected from Polar Cloud Socket.IO server")
            self._mark_cloud_disconnected()

        @self.sio.event
        def connect_error(data):
            logger.error(f"Socket.IO connection error: {data}")
            self.connected = False
            if self._cloud_down_since is None:
                self._cloud_down_since = time.time()
            self.authenticated = False
            self._auth_deadline = None
            self.write_status_file(error=f"Connection error: {data}")

        @self.sio.event
        def message(data):
            """Handle incoming messages from Polar Cloud"""
            try:
                if isinstance(data, str):
                    message_data = json.loads(data)
                else:
                    message_data = data
                self.handle_message(message_data)
            except Exception as e:
                logger.error(f"Error handling Socket.IO message: {e}")

        @self.sio.event
        def welcome(data):
            """Handle welcome message with challenge"""
            try:
                if isinstance(data, dict):
                    self.challenge = data.get("challenge")
                else:
                    logger.warning(f"Welcome received non-dict data: {type(data)} = {data}")
                    self.challenge = None
                logger.info(f"Received welcome from Polar Cloud, challenge={'SET' if self.challenge else 'NONE'}")

                # Reload config to ensure we have latest values
                self.load_config()

                # Check if we need to register
                self.serial_number = (self.config.get('polar_cloud', 'serial_number', fallback='') or '').strip() or None
                username = self.config.get('polar_cloud', 'username', fallback='').strip()
                pin = self.config.get('polar_cloud', 'pin', fallback='').strip()

                logger.debug(f"Config check - Serial: {'SET' if self.serial_number else 'MISSING'}, Username: {'SET' if username else 'MISSING'}, PIN: {'SET' if pin else 'MISSING'}")

                if not self.serial_number and username and pin:
                    logger.info("No serial number found, attempting registration")
                    self.register_printer(username, pin)
                elif self.serial_number:
                    logger.info("Serial number found, sending hello")
                    self.send_hello()
                else:
                    if not username and not pin:
                        logger.error("Not registered with Polar Cloud: no username or PIN configured. "
                                     "Open /polar-cloud/ on this printer's Mainsail/Fluidd address "
                                     f"to register, or set them in {self.config_file}")
                    elif not username:
                        logger.error("Username missing in polar_cloud.conf")
                    elif not pin:
                        logger.error("PIN missing in polar_cloud.conf")
                    else:
                        logger.error("Configuration error - please check polar_cloud.conf")
                    logger.warning("Cannot register or authenticate without proper credentials")
                    # Nothing to wait for until credentials are entered (the web
                    # UI's register reconnects), so don't let the hello watchdog
                    # reconnect every hello_timeout and repeat these errors.
                    self._auth_deadline = None
            except Exception as e:
                logger.error(f"Error handling welcome: {e}")

        @self.sio.event
        def registerResponse(data):
            """Handle registration response"""
            try:
                logger.info(f"Registration response received: {data}")

                if isinstance(data, dict):
                    status = data.get("status", "")
                    reason = data.get("reason", "")
                    serial_number = data.get("serialNumber", "")

                    if status == "SUCCESS" and reason == "SUCCESS" and serial_number:
                        self.serial_number = serial_number
                        self.config['polar_cloud']['serial_number'] = self.serial_number
                        self.save_config()
                        self.last_error = None
                        self.last_error_time = None
                        self.write_status_file()

                        logger.info(f"Successfully registered with serial number: {self.serial_number}")

                        # Disconnect and reconnect as per protocol
                        logger.info("Disconnecting after registration as per protocol")
                        self.sio.disconnect()
                        time.sleep(2)
                    else:
                        error_msg = f"Registration failed - Status: {status}, Reason: {reason}"
                        logger.error(error_msg)
                        self.write_status_file(error=error_msg)

                elif isinstance(data, str):
                    logger.warning(f"Received string response: {data}")
                    if data.upper() == "SUCCESS":
                        logger.error("Registration appears successful but no serial number provided")
                        self.write_status_file(error="Registration error: Server response missing serial number")
                    else:
                        logger.error(f"Registration failed: {data}")
                        self.write_status_file(error=f"Registration failed: {data}")
                else:
                    logger.error(f"Unexpected registration response format: {type(data)}")
                    self.write_status_file(error="Registration error: Unexpected response format")

            except Exception as e:
                logger.error(f"Error handling registration response: {e}")

        @self.sio.event
        def helloResponse(data):
            """Handle hello response"""
            try:
                logger.info(f"Hello response received: {data}")

                success = False
                reason = None

                if isinstance(data, dict):
                    status = data.get("status", "")
                    success = (status == "SUCCESS")

                    if status == "FAILED":
                        reason = data.get("message", "No error message provided")
                    elif status == "DELETED":
                        reason = "Printer has been deleted from Polar Cloud"
                        # Clear stale serial so the printer can re-register
                        logger.info("Clearing serial number from config to allow re-registration")
                        self.serial_number = None
                        if self.config.has_option('polar_cloud', 'serial_number'):
                            self.config.remove_option('polar_cloud', 'serial_number')
                            self.save_config()
                    elif not success:
                        reason = f"Unknown status: {status}"
                elif isinstance(data, str):
                    success = data.upper() == "SUCCESS"
                    reason = data if not success else None
                else:
                    reason = f"Unexpected response type: {type(data)}"

                # A definitive response arrived, so disarm the handshake watchdog
                # regardless of outcome (a FAILED response won't be fixed by
                # reconnecting, and we don't want a reconnect storm).
                self._auth_deadline = None

                if success:
                    logger.info("Hello response received successfully")
                    self.hello_sent = True
                    self.authenticated = True
                    # A connect_error racing the reconnect can restart the
                    # outage clock after connect cleared it; a successful hello
                    # proves the cloud is reachable.
                    self._cloud_down_since = None
                    self.last_error = None
                    self.last_error_time = None
                    self.write_status_file()

                    # Start status loop in background thread
                    self.start_status_loop()

                    # Request initial upload URLs
                    self.request_upload_url("idle")
                else:
                    logger.error(f"Hello failed - Response: {data}")
                    if reason:
                        logger.error(f"Failure reason: {reason}")
                    self.hello_sent = False
                    self.authenticated = False
                    self.write_status_file(error=f"Authentication failed: {reason}" if reason else "Authentication failed")

                    # If printer was deleted, disconnect so auto-reconnect
                    # triggers the registration flow with the cleared serial
                    if status == "DELETED":
                        logger.info("Disconnecting to re-register after DELETED status")
                        self.sio.disconnect()
            except Exception as e:
                logger.error(f"Error handling hello response: {e}")
                self.write_status_file(error=f"Authentication error: {e}")

        @self.sio.event
        def getUrlResponse(data):
            """Handle upload URL response"""
            try:
                status = data.get("status")
                upload_type = data.get("type")
                url = data.get("url")
                fields = data.get("fields", {})
                expires = data.get("expires")
                max_size = data.get("maxSize")
                content_type = data.get("contentType")

                if status == "SUCCESS" and upload_type and url:
                    self.upload_urls[upload_type] = {
                        'url': url,
                        'fields': fields,
                        'expires': expires,
                        'maxSize': max_size,
                        'contentType': content_type
                    }
                    self.upload_url_received_time[upload_type] = time.time()
                    logger.info(f"Received upload URL for type: {upload_type}, expires in {expires}s")
                else:
                    logger.warning(f"Failed to get upload URL: status={status}, type={upload_type}")
            except Exception as e:
                logger.error(f"Error handling upload URL response: {e}")

        @self.sio.event
        def print(data):
            """Handle print command"""
            try:
                self.execute_print_command(data)
            except Exception as e:
                logger.error(f"Error handling print command: {e}")

        @self.sio.event
        def cancel(data):
            """Handle cancel command"""
            try:
                self.execute_cancel_command()
            except Exception as e:
                logger.error(f"Error handling cancel command: {e}")

        @self.sio.event
        def update(data):
            """Handle update command from cloud"""
            try:
                logger.info("Received update command from Polar Cloud")
                self.execute_update_command()
            except Exception as e:
                logger.error(f"Error handling update command: {e}")

        @self.sio.event
        def pause(data):
            """Handle pause command"""
            try:
                self.execute_pause_command()
            except Exception as e:
                logger.error(f"Error handling pause command: {e}")

        @self.sio.event
        def resume(data):
            """Handle resume command"""
            try:
                self.execute_resume_command()
            except Exception as e:
                logger.error(f"Error handling resume command: {e}")

        @self.sio.event
        def delete(data):
            """Handle delete command"""
            try:
                self.execute_delete_command()
            except Exception as e:
                logger.error(f"Error handling delete command: {e}")

        @self.sio.event
        def temperature(data):
            """Handle temperature command"""
            try:
                self.execute_temperature_command(data)
            except Exception as e:
                logger.error(f"Error handling temperature command: {e}")

    def load_config(self):
        """Load configuration from file with error handling"""
        try:
            if os.path.exists(self.config_file):
                logger.debug(f"Loading config from: {self.config_file}")

                if not os.access(self.config_file, os.R_OK):
                    logger.error(f"Cannot read config file: {self.config_file}")
                    return

                self.config.clear()
                result = self.config.read(self.config_file)

                if not result:
                    logger.error(f"Failed to parse config file: {self.config_file}")
                    return

                if not self.config.has_section('polar_cloud'):
                    logger.error(f"Config file missing [polar_cloud] section")
                    return

                logger.debug("Config loaded successfully")
                self._apply_detected_printer_make()
            else:
                logger.info(f"Config file not found, creating default: {self.config_file}")
                self.config['polar_cloud'] = {
                    'server_url': 'https://printer4.polar3d.com',
                    'username': '',
                    'pin': '',
                    'machine_type': 'Cartesian',
                    'printer_type': 'Cartesian',
                    'manufacturer': 'kl',
                    'verbose': 'false',
                    'max_image_size': '150000',
                    'webcam_enabled': 'true'
                }
                self._apply_detected_printer_make()
                self.save_config()
        except Exception as e:
            logger.error(f"Error loading config: {e}")

    def _apply_detected_printer_make(self):
        """Fill in printer_type from the printer's own model info.

        Installers write a generic template (printer_type = Cartesian), so a
        known printer such as a Creality K1C would otherwise report a generic
        make to Polar Cloud. A value the user chose is never overwritten.
        """
        current = self.config.get('polar_cloud', 'printer_type', fallback='').strip()
        if current.lower() not in PLACEHOLDER_PRINTER_TYPES:
            return
        make = detect_printer_make()
        if not make:
            return
        self.config['polar_cloud']['printer_type'] = make
        logger.info(f"Detected printer make: {make}")
        try:
            self.save_config()
        except OSError as e:
            logger.warning(f"Could not save detected printer make: {e}")

    def save_config(self):
        """Save configuration to file"""
        os.makedirs(os.path.dirname(self.config_file), exist_ok=True)
        with open(self.config_file, 'w') as f:
            self.config.write(f)

    def restore_job_state(self):
        """Detect cloud job by filename pattern if service restarts mid-print"""
        try:
            response = requests.get(
                f"{self.moonraker_url}/printer/objects/query?print_stats",
                timeout=5
            )
            if response.status_code != 200:
                return

            data = response.json()
            result = data.get('result', {})
            status = result.get('status', result)
            print_stats = status.get('print_stats', {})
            printer_state = print_stats.get('state', 'standby')
            filename = print_stats.get('filename', '')

            if printer_state not in ['printing', 'paused']:
                return

            # Detect cloud job by filename pattern:
            # - polar_cloud_{job_id}.gcode (legacy format)
            # - {jobname}_cloud_{job_id}.gcode (new format with job name)
            import re
            match = re.match(r'(?:polar_cloud_|.*_cloud_)([a-zA-Z0-9-]+)\.gcode', filename)
            if match:
                job_id = match.group(1)
                self.current_job_id = job_id
                self.is_printing_cloud_job = True
                logger.info(f"Detected cloud job from filename: job_id={job_id}")

        except Exception as e:
            logger.debug(f"Could not check for active cloud job: {e}")

    def get_problems(self):
        """Return the ongoing conditions that keep this printer offline.

        Each entry is {"code", "message", "since"} with a message a user can
        act on. Brief blips are ignored; only conditions lasting longer than
        a minute (or configuration gaps) are reported.
        """
        problems = []
        now = time.time()

        def since(ts):
            return datetime.fromtimestamp(ts).isoformat() if ts else None

        conn = self.moonraker_conn
        if conn and conn.down_since is not None and now - conn.down_since > 60:
            problems.append({
                "code": "moonraker_unreachable",
                "message": "Moonraker is not responding, so Polar Cloud cannot see or "
                           "control the printer. Check moonraker.log; after a firmware "
                           "update, moonraker.conf may be missing.",
                "since": since(conn.down_since),
            })
        elif self._klippy_down_since is not None and now - self._klippy_down_since > 60:
            detail = f" Klipper says: {self._klippy_down_message}" if self._klippy_down_message else ""
            problems.append({
                "code": "klipper_not_ready",
                "message": "Klipper is not ready, so Polar Cloud cannot print. Check "
                           "printer.cfg and klippy.log, then restart Klipper." + detail,
                "since": since(self._klippy_down_since),
            })

        if not self.serial_number:
            username = self.config.get('polar_cloud', 'username', fallback='').strip()
            pin = self.config.get('polar_cloud', 'pin', fallback='').strip()
            if not username or not pin:
                problems.append({
                    "code": "not_registered",
                    "message": "This printer is not registered with Polar Cloud. "
                               "Enter your Polar Cloud email and PIN to register.",
                    "since": None,
                })

        if self._cloud_down_since is not None and now - self._cloud_down_since > 60:
            problems.append({
                "code": "cloud_unreachable",
                "message": "Cannot connect to the Polar Cloud server. Check the "
                           "printer's internet connection.",
                "since": since(self._cloud_down_since),
            })

        return problems

    def write_status_file(self, error=None):
        """Write current status to file for Moonraker plugin"""
        try:
            self._last_status_file_write = time.time()
            if error:
                self.last_error = error
                self.last_error_time = datetime.now().isoformat()

            status = {
                "connected": self.connected,
                "authenticated": self.authenticated,
                "serial_number": self.serial_number or "",
                "username": self.config.get('polar_cloud', 'username', fallback=''),
                "machine_type": self.config.get('polar_cloud', 'machine_type', fallback='Cartesian'),
                "printer_type": self.config.get('polar_cloud', 'printer_type', fallback='Cartesian'),
                "manufacturer": self.config.get('polar_cloud', 'manufacturer', fallback='kl'),
                "last_update": datetime.now().isoformat(),
                "challenge": self.challenge or "",
                "webcam_enabled": self.config.get('polar_cloud', 'webcam_enabled', fallback='true').lower() == 'true',
                "last_error": self.last_error,
                "last_error_time": self.last_error_time,
                "problems": self.get_problems()
            }

            with open(self.status_file, 'w') as f:
                json.dump(status, f)

        except Exception as e:
            logger.debug(f"Error writing status file: {e}")

    def ensure_keys(self):
        """Generate or load RSA key pair.

        Supports both cryptography library (preferred) and pure-Python rsa library (fallback).
        The rsa library is slower for key generation (~90s on ARM) but works on embedded systems
        where cryptography cannot be installed (requires Rust compiler).
        """
        key_file = os.path.join(PRINTER_DATA_PATH, 'config/polar_cloud_key.pem')

        if HAS_CRYPTOGRAPHY:
            # Use cryptography library (faster, preferred)
            if os.path.exists(key_file):
                with open(key_file, 'rb') as f:
                    self.private_key = serialization.load_pem_private_key(
                        f.read(), password=None, backend=default_backend()
                    )
            else:
                logger.info("Generating RSA key pair (using cryptography)...")
                self.private_key = crypto_rsa.generate_private_key(
                    public_exponent=65537,
                    key_size=2048,
                    backend=default_backend()
                )

                with open(key_file, 'wb') as f:
                    f.write(self.private_key.private_bytes(
                        encoding=serialization.Encoding.PEM,
                        format=serialization.PrivateFormat.PKCS8,
                        encryption_algorithm=serialization.NoEncryption()
                    ))

                os.chmod(key_file, 0o600)
                logger.info("RSA key pair generated successfully")

            self.public_key = self.private_key.public_key()
            self._use_pyrsa = False

        elif HAS_RSA:
            # Use pure-Python rsa library (slower, but works on embedded systems)
            if os.path.exists(key_file):
                with open(key_file, 'rb') as f:
                    pem_data = f.read()
                    self.private_key = pyrsa.PrivateKey.load_pkcs1(pem_data)
                    self.public_key = pyrsa.PublicKey(self.private_key.n, self.private_key.e)
            else:
                logger.info("Generating RSA key pair (using pure-Python rsa - this may take ~90 seconds)...")
                (self.public_key, self.private_key) = pyrsa.newkeys(2048)
                logger.info("RSA key pair generated successfully")

                # Save in PKCS#1 format (what pyrsa uses)
                with open(key_file, 'wb') as f:
                    f.write(self.private_key.save_pkcs1())

                os.chmod(key_file, 0o600)

            self._use_pyrsa = True
        else:
            raise RuntimeError("No RSA library available. Install 'cryptography' or 'rsa' package.")

    def sign_challenge(self, challenge):
        """Sign a challenge string with the private key.

        Returns the raw signature bytes.
        """
        challenge_bytes = challenge.encode('utf-8')

        if HAS_CRYPTOGRAPHY and not getattr(self, '_use_pyrsa', False):
            # Use cryptography library
            return self.private_key.sign(
                challenge_bytes,
                padding.PKCS1v15(),
                hashes.SHA256()
            )
        elif HAS_RSA:
            # Use pure-Python rsa library
            return pyrsa.sign(challenge_bytes, self.private_key, 'SHA-256')
        else:
            raise RuntimeError("No RSA library available")

    def get_current_version(self):
        """Get current version from git tags"""
        try:
            script_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

            result = subprocess.run(
                ["git", "describe", "--tags", "--abbrev=0"],
                cwd=script_dir,
                capture_output=True,
                text=True,
                timeout=10
            )

            if result.returncode == 0:
                version = result.stdout.strip()
                if version.startswith('v'):
                    version = version[1:]
                logger.info(f"Detected version from git: {version}")
                return version
            else:
                result = subprocess.run(
                    ["git", "rev-parse", "--short", "HEAD"],
                    cwd=script_dir,
                    capture_output=True,
                    text=True,
                    timeout=10
                )
                if result.returncode == 0:
                    commit = result.stdout.strip()
                    version = f"dev-{commit}"
                    logger.info(f"Using development version: {version}")
                    return version

        except Exception as e:
            logger.debug(f"Could not get version from git: {e}")

        # Tarball installs (no git, e.g. install_embedded.sh) record the
        # installed release in a VERSION file.
        try:
            version_file = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'VERSION')
            with open(version_file) as f:
                version = f.read().strip()
            if version:
                version = version[1:] if version.startswith('v') else version
                logger.info(f"Detected version from VERSION file: {version}")
                return version
        except OSError:
            pass

        fallback_version = "1.0.0-unknown"
        logger.warning(f"Could not determine version, using fallback: {fallback_version}")
        return fallback_version

    def get_mac_address(self):
        """Get MAC address for printer identification"""
        mac = ':'.join(('%012X' % uuid.getnode())[i:i+2] for i in range(0, 12, 2))
        return mac

    def get_ip_address(self):
        """Get local IP address"""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                return s.getsockname()[0]
        except Exception:
            return "127.0.0.1"

    def check_for_updates(self):
        """Check GitHub for the latest version"""
        try:
            current_time = time.time()
            if current_time - self.last_version_check < 3600:  # 1 hour
                return

            self.last_version_check = current_time

            response = requests.get(
                "https://api.github.com/repos/Polar3D/polar-cloud-klipper/releases/latest",
                timeout=10
            )

            if response.status_code == 200:
                release_data = response.json()
                latest_tag = release_data.get("tag_name", "")

                if latest_tag.startswith('v'):
                    latest_tag = latest_tag[1:]

                self.latest_version = latest_tag
                logger.info(f"Version check: running={self.running_version}, latest={self.latest_version}")
            else:
                logger.warning(f"Failed to check for updates: HTTP {response.status_code}")

        except Exception as e:
            logger.error(f"Error checking for updates: {e}")

    def send_version_info(self):
        """Send version information to Polar Cloud"""
        try:
            self.check_for_updates()

            version_data = {
                "serialNumber": self.serial_number or "",
                "runningVersion": self.running_version
            }

            if self.latest_version:
                version_data["latestVersion"] = self.latest_version

            self.sio.emit("setVersion", version_data)
            logger.debug(f"Sent version info: running={self.running_version}")

        except Exception as e:
            logger.error(f"Error sending version info: {e}")

    def get_moonraker_data(self, endpoint):
        """Get data from Moonraker API.

        Uses WebSocket cached data when available, falls back to HTTP.
        """
        # Try to use cached WebSocket data for common queries
        if self.moonraker_conn and self.moonraker_conn.connected:
            cached = self._get_cached_moonraker_data(endpoint)
            if cached is not None:
                return cached

        # Fall back to HTTP
        try:
            response = requests.get(f"{self.moonraker_url}/{endpoint}", timeout=5)
            if response.status_code == 200:
                return response.json()
        except Exception as e:
            # The WebSocket connection already reports ongoing outages.
            in_outage = self.moonraker_conn and self.moonraker_conn.down_since is not None
            level = logging.DEBUG if in_outage else logging.ERROR
            logger.log(level, f"Error getting Moonraker data from {endpoint}: {e}")
        return None

    def _get_cached_moonraker_data(self, endpoint):
        """Get data from WebSocket cache if available."""
        state = self.moonraker_conn.get_printer_state()
        if not state:
            return None

        # Map common endpoints to cached data
        # Format: printer/objects/query?object1&object2
        if endpoint.startswith("printer/objects/query?"):
            query_part = endpoint.split("?", 1)[1]
            objects = query_part.split("&")

            result_status = {}
            for obj in objects:
                # Handle objects like "heater_bed" or with sub-keys
                obj_name = obj.split("=")[0] if "=" in obj else obj
                if obj_name in state:
                    result_status[obj_name] = state[obj_name]

            if result_status:
                return {'result': {'status': result_status}}

        elif endpoint == "printer/info":
            # For printer/info, we need webhooks state. Once Klippy leaves
            # ready, the cached webhooks can be stale, so ask Moonraker.
            if 'webhooks' in state and self.moonraker_conn.klippy_ready.is_set():
                webhooks = state['webhooks']
                return {
                    'result': {
                        'state': webhooks.get('state', 'ready'),
                        'state_message': webhooks.get('state_message', '')
                    }
                }

        return None

    def get_job_progress(self):
        """Get detailed job progress information from Moonraker"""
        try:
            virtual_sdcard = self.get_moonraker_data("printer/objects/query?virtual_sdcard")
            if virtual_sdcard and 'result' in virtual_sdcard and 'virtual_sdcard' in virtual_sdcard['result']:
                sdcard_data = virtual_sdcard['result']['virtual_sdcard']

                if 'file_size' in sdcard_data:
                    self.job_file_size = sdcard_data['file_size']
                if 'file_position' in sdcard_data:
                    self.job_bytes_read = sdcard_data['file_position']

            return {
                'file_size': self.job_file_size,
                'bytes_read': self.job_bytes_read,
                'filament_used': self.job_filament_used
            }
        except Exception as e:
            logger.error(f"Error getting job progress: {e}")
            return {
                'file_size': 0,
                'bytes_read': 0,
                'filament_used': 0
            }

    def get_printer_status(self):
        """Get current printer status from Moonraker"""
        try:
            if self.current_status_override is not None:
                return {
                    "serialNumber": self.serial_number or "",
                    "status": self.current_status_override,
                    "progress": "Updating" if self.current_status_override == self.PSTATE_UPDATING else "Override",
                    "progressDetail": "Software update in progress...",
                    "estimatedTime": "0",
                    "printSeconds": 0,
                    "tool0": 0.0,
                    "tool1": 0.0,
                    "bed": 0.0,
                    "targetTool0": 0
                }

            printer_info = self.get_moonraker_data("printer/info")
            print_stats = self.get_moonraker_data("printer/objects/query?print_stats")
            virtual_sdcard = self.get_moonraker_data("printer/objects/query?virtual_sdcard")
            toolhead = self.get_moonraker_data("printer/objects/query?toolhead")
            heaters = self.get_moonraker_data("printer/objects/query?heater_bed&extruder&extruder1&heater_chamber")

            status = self.PSTATE_IDLE
            progress = "Idle"
            progress_detail = "Idle"
            estimated_time = "0"
            print_seconds = 0
            filament_used = "0"
            start_time = ""
            bytes_read = 0
            file_size = 0

            # Parse print_stats from Moonraker response
            stats = None
            if print_stats and 'result' in print_stats:
                # Moonraker returns data under result.status.print_stats
                result_data = print_stats['result']
                if 'status' in result_data and 'print_stats' in result_data['status']:
                    stats = result_data['status']['print_stats']
                elif 'print_stats' in result_data:
                    stats = result_data['print_stats']

            # Parse virtual_sdcard for file position/size (not all Moonraker versions include these in print_stats)
            vsd = None
            if virtual_sdcard and 'result' in virtual_sdcard:
                result_data = virtual_sdcard['result']
                if 'status' in result_data and 'virtual_sdcard' in result_data['status']:
                    vsd = result_data['status']['virtual_sdcard']
                elif 'virtual_sdcard' in result_data:
                    vsd = result_data['virtual_sdcard']

            klippy_state = None
            klippy_message = ""
            if printer_info and isinstance(printer_info.get('result'), dict):
                klippy_state = printer_info['result'].get('state')
                # First line only; Klipper appends restart instructions
                klippy_message = (printer_info['result'].get('state_message') or '').strip().split('\n')[0][:200]

            if klippy_state in ('error', 'startup', 'disconnected'):
                if self._klippy_down_since is None:
                    self._klippy_down_since = time.time()
                self._klippy_down_message = klippy_message
            elif klippy_state is not None:
                self._klippy_down_since = None

            conn = self.moonraker_conn
            moonraker_down = (conn.down_since is not None) if conn else print_stats is None

            if moonraker_down:
                # Klipper keeps printing without Moonraker, so this is a lost
                # link, not a failed job. Report Disconnected (13), which
                # monitor_print_completion does not treat as a terminal state;
                # Error (12) would cancel an in-progress cloud job.
                status = self.PSTATE_OFFLINE
                progress = "Disconnected"
                progress_detail = "Moonraker is not responding"
            elif klippy_state in ('error', 'startup', 'disconnected'):
                # Klipper isn't running (config error, MCU unreachable, still
                # starting), so there is no printer to report as Idle. Like a
                # Moonraker outage this is Offline (13), not Error (12), so a
                # restart doesn't cancel a cloud job.
                status = self.PSTATE_OFFLINE
                progress = "Klipper not ready"
                progress_detail = klippy_message or f"Klipper state: {klippy_state}"
            elif self.job_is_preparing and self.is_printing_cloud_job and self.current_job_id:
                status = self.PSTATE_PREPARING
                progress = "Preparing to print a job"
                progress_detail = f"Downloading file for job: {self.current_job_id}"
                start_time = self.job_start_time or ""
            elif stats:
                state = stats.get('state', 'standby')
                filename = stats.get('filename', '')

                if state == 'printing':
                    print_seconds = int(stats.get('print_duration', 0))
                    estimated_time = str(int(stats.get('total_duration', 0)))

                    logger.info(f"Printing state: is_cloud={self.is_printing_cloud_job}, job_id={self.current_job_id}, print_seconds={print_seconds}")

                    if self.job_is_cancelling and self.is_printing_cloud_job:
                        status = self.PSTATE_CANCELLING
                        progress = "Killing Job"
                    elif print_seconds == 0:
                        # Printer is in "printing" state but no actual printing yet
                        # This means it's preparing (leveling, heating, etc.)
                        status = self.PSTATE_PREPARING
                        progress = "Preparing"
                        progress_detail = "Leveling and heating"
                    elif self.is_printing_cloud_job:
                        status = self.PSTATE_PRINTING
                        progress = "Job Printing"
                    else:
                        status = self.PSTATE_SERIAL
                        progress = "Job Printing"

                    # Get file position/size from virtual_sdcard (primary) or print_stats (fallback)
                    if vsd:
                        file_position = vsd.get('file_position', 0)
                        file_size = vsd.get('file_size', 0)
                    else:
                        file_position = stats.get('file_position', 0)
                        file_size = stats.get('file_size', 0)
                    bytes_read = file_position

                    filament_used = str(int(stats.get('filament_used', 0)))

                    if stats.get('print_start_time'):
                        start_time = datetime.fromtimestamp(stats['print_start_time']).isoformat() + 'Z'

                    # Calculate progress from file position (more accurate than duration)
                    if file_size > 0:
                        progress_pct = (file_position / file_size) * 100
                        progress_detail = f"Printing: {progress_pct:.1f}%"
                    else:
                        progress_detail = "Printing"

                elif state == 'paused':
                    status = self.PSTATE_PAUSED
                    progress = "Job Paused"
                    print_seconds = int(stats.get('print_duration', 0))
                    estimated_time = str(int(stats.get('total_duration', 0)))

                    # Get file position/size from virtual_sdcard (primary) or print_stats (fallback)
                    if vsd:
                        file_position = vsd.get('file_position', 0)
                        file_size = vsd.get('file_size', 0)
                    else:
                        file_position = stats.get('file_position', 0)
                        file_size = stats.get('file_size', 0)
                    bytes_read = file_position
                    filament_used = str(int(stats.get('filament_used', 0)))

                    if stats.get('print_start_time'):
                        start_time = datetime.fromtimestamp(stats['print_start_time']).isoformat() + 'Z'

                    # Calculate progress from file position (more accurate than duration)
                    if file_size > 0:
                        progress_pct = (file_position / file_size) * 100
                        progress_detail = f"Paused: {progress_pct:.1f}%"

                elif state == 'complete':
                    if self.is_printing_cloud_job and self.current_job_id:
                        status = self.PSTATE_POSTPROCESSING
                        progress = "Post processing job"
                    else:
                        status = self.PSTATE_COMPLETE
                        progress = "Complete"

                    print_seconds = int(stats.get('print_duration', 0))
                    estimated_time = str(int(stats.get('total_duration', 0)))

                    # Get file position/size from virtual_sdcard (primary) or print_stats (fallback)
                    if vsd:
                        file_position = vsd.get('file_position', 0)
                        file_size = vsd.get('file_size', 0)
                    else:
                        file_position = stats.get('file_position', 0)
                        file_size = stats.get('file_size', 0)
                    bytes_read = file_position if file_position > 0 else file_size
                    filament_used = str(int(stats.get('filament_used', 0)))

                    if stats.get('print_start_time'):
                        start_time = datetime.fromtimestamp(stats['print_start_time']).isoformat() + 'Z'

                    progress_detail = "Complete: 100.0%"

                elif state == 'error':
                    status = self.PSTATE_ERROR
                    progress = "Error"
                    progress_detail = "Error"

                elif state == 'cancelled':
                    # Moonraker uses British spelling "cancelled"
                    status = self.PSTATE_CANCELLING
                    progress = "Cancelled"
                    progress_detail = "Print was cancelled"

            # Get temperature data
            tool0 = 0.0
            tool1 = 0.0
            bed_temp = 0.0
            chamber_temp = 0.0
            target_tool0 = 0.0
            target_tool1 = 0.0
            target_bed = 0.0
            target_chamber = 0.0

            if heaters and 'result' in heaters:
                # Moonraker returns data under result.status
                status_data = heaters['result'].get('status', heaters['result'])

                if 'extruder' in status_data:
                    extruder = status_data['extruder']
                    tool0 = round(extruder.get('temperature', 0), 1)
                    target_tool0 = round(extruder.get('target', 0), 1)

                if 'extruder1' in status_data:
                    extruder1 = status_data['extruder1']
                    tool1 = round(extruder1.get('temperature', 0), 1)
                    target_tool1 = round(extruder1.get('target', 0), 1)

                if 'heater_bed' in status_data:
                    bed = status_data['heater_bed']
                    bed_temp = round(bed.get('temperature', 0), 1)
                    target_bed = round(bed.get('target', 0), 1)

                # Check for chamber heater (K1 may have this)
                if 'heater_chamber' in status_data:
                    chamber = status_data['heater_chamber']
                    chamber_temp = round(chamber.get('temperature', 0), 1)
                    target_chamber = round(chamber.get('target', 0), 1)

            status_dict = {
                "serialNumber": self.serial_number or "",
                "status": status,
                "progress": progress,
                "progressDetail": progress_detail,
                "estimatedTime": estimated_time,
                "printSeconds": print_seconds,
                "tool0": tool0,
                "tool1": tool1,
                "bed": bed_temp,
                "targetTool0": target_tool0,
                "targetTool1": target_tool1,
                "targetBed": target_bed,
            }

            # Add chamber if available
            if chamber_temp > 0 or target_chamber > 0:
                status_dict["chamber"] = chamber_temp
                status_dict["targetChamber"] = target_chamber

            if filament_used != "0":
                status_dict["filamentUsed"] = filament_used
            if start_time:
                status_dict["startTime"] = start_time
            if bytes_read > 0:
                status_dict["bytesRead"] = bytes_read
            if file_size > 0:
                status_dict["fileSize"] = file_size
            if self.current_job_id:
                status_dict["jobId"] = self.current_job_id
                if self.current_stl_file:
                    status_dict["stlFile"] = self.current_stl_file
                if self.current_config_file:
                    status_dict["configFile"] = self.current_config_file

            return status_dict

        except Exception as e:
            logger.error(f"Error getting printer status: {e}")
            # Not PSTATE_ERROR: monitor_print_completion treats that as terminal
            # and would cancel a cloud job over a transient failure here.
            return {
                "serialNumber": self.serial_number or "",
                "status": self.PSTATE_OFFLINE,
                "progress": "Disconnected",
                "progressDetail": "Could not read printer status",
                "estimatedTime": "0",
                "printSeconds": 0,
                "tool0": 0.0,
                "tool1": 0.0,
                "bed": 0.0,
                "targetTool0": 0
            }

    def ensure_mjpg_stream(self):
        """Start the camera's MJPEG stream on port 8080 if firmware no longer does.

        Creality K1-series firmware runs cam_app for the camera, which shares
        frames over memfd. Older firmware also started mjpg_streamer on 8080
        (the port Mainsail's /webcam/ and our snapshots use); 1.3.5.x only
        streams over WebRTC. Rather than keying on firmware versions, check
        what's actually there: if the camera is up and nothing serves 8080,
        start mjpg_streamer the way Creality's /usr/bin/auto_uvc.sh did,
        using its pidfile name so a firmware that starts its own won't add a
        second copy. Setting manage_webcam_stream = false turns this off.
        """
        if self.config.get('polar_cloud', 'manage_webcam_stream', fallback='true').strip().lower() \
                in ('false', 'no', 'off', '0'):
            return
        now = time.time()
        if now - self._last_stream_check < 300:
            return
        self._last_stream_check = now

        if not (os.path.isfile(MJPG_STREAMER) and os.path.isfile(MJPG_MEMFD_PLUGIN)):
            return
        devices = sorted(glob.glob('/dev/v4l/by-id/main-video-*'))
        if not devices:
            return
        try:
            if subprocess.run(['pidof', 'cam_app'], capture_output=True).returncode != 0:
                return
        except OSError:
            return
        try:
            with socket.create_connection(('127.0.0.1', MJPG_PORT), timeout=2):
                return  # something already serves the stream
        except OSError:
            pass

        pidfile = f"/var/run/{os.path.basename(devices[0])}_mjpg.pid"
        output = f"output_http.so -p {MJPG_PORT}"
        if os.path.isdir(MJPG_WWW):
            output = f"output_http.so -w {MJPG_WWW} -p {MJPG_PORT}"
        env = dict(os.environ, LD_LIBRARY_PATH=os.path.dirname(MJPG_MEMFD_PLUGIN))
        try:
            result = subprocess.run(
                ['start-stop-daemon', '-S', '-b', '-m', '-p', pidfile,
                 '--exec', MJPG_STREAMER, '--', '-i', 'input_memfd.so -t 0', '-o', output],
                env=env, capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                logger.info(f"Started mjpg_streamer on port {MJPG_PORT} for the printer camera")
            else:
                logger.warning(f"Could not start mjpg_streamer: {result.stdout or result.stderr}".strip())
        except (OSError, subprocess.SubprocessError) as e:
            logger.warning(f"Could not start mjpg_streamer: {e}")

    def ensure_moonraker_service_allowed(self):
        """Let Moonraker restart polar_cloud when it updates the plugin.

        [update_manager polar_cloud] lists polar_cloud under managed_services,
        but Moonraker only restarts services named in moonraker.asvc. Older
        generic installs never added it, so Moonraker shows a "not permitted
        to restart service" warning and updates keep running the old code
        until a reboot. Moonraker reads the file at startup, so this takes
        effect the next time Moonraker restarts.
        """
        asvc_file = os.path.join(PRINTER_DATA_PATH, 'moonraker.asvc')
        moonraker_conf = os.path.join(PRINTER_DATA_PATH, 'config', 'moonraker.conf')
        try:
            if not os.path.isfile(asvc_file) or not os.path.isfile(moonraker_conf):
                return
            with open(moonraker_conf) as f:
                if not re.search(r'^managed_services:.*\bpolar_cloud\b', f.read(), re.MULTILINE):
                    return
            with open(asvc_file) as f:
                content = f.read()
            if 'polar_cloud' in content.split():
                return
            with open(asvc_file, 'a') as f:
                if content and not content.endswith('\n'):
                    f.write('\n')
                f.write('polar_cloud\n')
            logger.info(f"Added polar_cloud to {asvc_file} so Moonraker can restart it after updates")
        except OSError as e:
            logger.warning(f"Could not add polar_cloud to {asvc_file}: {e}")

    def ensure_update_manager_path(self):
        """Point [update_manager polar_cloud] at the checkout we run from.

        The first installers used ~/polar-cloud; later ones use
        ~/polar-cloud-klipper but leave an existing update_manager section
        alone. After a reinstall the section points at a directory that no
        longer exists, so Moonraker drops it with warnings and the printer
        never gets updates. Only a path that doesn't exist is replaced, never
        one the user set to a real directory. Moonraker reads moonraker.conf
        at startup, so this takes effect the next time Moonraker restarts.
        """
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        moonraker_conf = os.path.join(PRINTER_DATA_PATH, 'config', 'moonraker.conf')
        if not os.path.isdir(os.path.join(repo_dir, '.git')) or not os.path.isfile(moonraker_conf):
            return
        try:
            with open(moonraker_conf) as f:
                lines = f.readlines()
            in_section = False
            for i, line in enumerate(lines):
                stripped = line.strip()
                if stripped.startswith('['):
                    in_section = stripped == '[update_manager polar_cloud]'
                    continue
                match = re.match(r'path\s*[:=]\s*(.+)$', stripped) if in_section else None
                if not match:
                    continue
                old_path = match.group(1).strip()
                if os.path.isdir(os.path.expanduser(old_path)):
                    return
                lines[i] = f"path: {repo_dir}\n"
                # Write in place rather than replace, in case it's a symlink
                with open(moonraker_conf, 'w') as f:
                    f.writelines(lines)
                logger.warning(f"[update_manager polar_cloud] path {old_path} does not exist; "
                               f"changed it to {repo_dir} in {moonraker_conf}. Moonraker will "
                               "manage Polar Cloud updates again after its next restart.")
                return
        except OSError as e:
            logger.warning(f"Could not check the update_manager path in {moonraker_conf}: {e}")

    def remove_stray_script_copies(self):
        """Delete repo-root copies of scripts/*.py that old installers made.

        Moonraker reports them as untracked files. Only exact copies are
        removed, so anything a user edited stays.
        """
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for src in glob.glob(os.path.join(repo_dir, 'scripts', '*.py')):
            copy = os.path.join(repo_dir, os.path.basename(src))
            try:
                if os.path.isfile(copy):
                    with open(src, 'rb') as a, open(copy, 'rb') as b:
                        if a.read() == b.read():
                            os.remove(copy)
                            logger.info(f"Removed stray copy {copy} (the original is in scripts/)")
            except OSError as e:
                logger.debug(f"Could not remove {copy}: {e}")

    def capture_webcam_image(self):
        """Capture image from webcam"""
        self.ensure_mjpg_stream()
        try:
            # Get max image size from config
            max_size = int(self.config.get('polar_cloud', 'max_image_size', fallback='150000'))

            # Try Moonraker webcam endpoint first
            response = requests.get(f"{self.moonraker_url}/webcam/?action=snapshot", timeout=10)
            if response.status_code == 200 and len(response.content) <= max_size:
                return response.content

            # Try direct mjpg-streamer with quality parameters to reduce size
            # mjpg-streamer supports ?quality=N parameter (1-100)
            for quality in [50, 30, 20]:
                try:
                    response = requests.get(f"http://localhost:8080/?action=snapshot&quality={quality}", timeout=10)
                    if response.status_code == 200 and len(response.content) <= max_size:
                        logger.debug(f"Captured webcam image with quality={quality}, size={len(response.content)}")
                        return response.content
                except:
                    pass

            # Fallback to standard snapshot (may be too large without PIL)
            response = requests.get("http://localhost:8080/?action=snapshot", timeout=10)
            if response.status_code == 200:
                return response.content

            logger.debug("No webcam available for snapshot")
            return None

        except requests.exceptions.ConnectionError:
            logger.debug("Webcam not configured or unavailable")
            return None
        except Exception as e:
            logger.warning(f"Unexpected error capturing webcam image: {e}")
            return None

    def get_webcam_settings(self):
        """Get webcam transformation settings"""
        try:
            manual_flip_h = self.config.get('polar_cloud', 'flip_horizontal', fallback=None)
            manual_flip_v = self.config.get('polar_cloud', 'flip_vertical', fallback=None)
            manual_rotation = self.config.get('polar_cloud', 'rotation', fallback=None)

            if manual_flip_h is not None or manual_flip_v is not None or manual_rotation is not None:
                return {
                    'flip_horizontal': manual_flip_h and manual_flip_h.lower() == 'true',
                    'flip_vertical': manual_flip_v and manual_flip_v.lower() == 'true',
                    'rotation': int(manual_rotation) if manual_rotation else 0
                }

            response = requests.get(f"{self.moonraker_url}/server/database/item?namespace=webcams", timeout=5)
            if response.status_code == 200:
                data = response.json()
                webcam_config = data.get('result', {}).get('value', {})

                for camera_id, camera_data in webcam_config.items():
                    return {
                        'flip_horizontal': camera_data.get('flipX', False),
                        'flip_vertical': camera_data.get('flipY', False),
                        'rotation': camera_data.get('rotate', 0)
                    }

            response = requests.get(f"{self.moonraker_url}/server/database/item?namespace=fluidd&key=cameras", timeout=5)
            if response.status_code == 200:
                data = response.json()
                cameras = data.get('result', {}).get('value', [])
                if cameras:
                    camera = cameras[0]
                    return {
                        'flip_horizontal': camera.get('flipX', camera.get('flip_horizontal', False)),
                        'flip_vertical': camera.get('flipY', camera.get('flip_vertical', False)),
                        'rotation': camera.get('rotation', camera.get('rotate', 0))
                    }

        except Exception as e:
            logger.debug(f"Could not get frontend webcam settings: {e}")

        return {
            'flip_horizontal': False,
            'flip_vertical': False,
            'rotation': 0
        }

    def _probe_mjpeg_stream(self, url):
        """Return True if url responds with HTTP 200 and an MJPEG/JPEG Content-Type."""
        try:
            with requests.get(url, stream=True, timeout=(1.5, 2.0)) as response:
                if response.status_code != 200:
                    return False
                content_type = response.headers.get('Content-Type', '').lower()
                return (
                    'multipart/x-mixed-replace' in content_type
                    or 'image/jpeg' in content_type
                )
        except requests.RequestException:
            return False

    def _moonraker_stream_candidates(self, local_ip):
        """Discover candidate LAN MJPEG URLs from Moonraker's webcam config."""
        raw_urls = []
        listed = False
        try:
            response = requests.get(
                f"{self.moonraker_url}/server/webcams/list", timeout=2
            )
            if response.status_code == 200:
                listed = True
                webcams = response.json().get('result', {}).get('webcams', [])
                if isinstance(webcams, list):
                    for cam in webcams:
                        raw = _extract_mjpeg_stream_url(cam)
                        if raw:
                            raw_urls.append(raw)
        except Exception as e:
            logger.debug(f"Could not query /server/webcams/list: {e}")

        if not listed:
            # Older Moonraker without /server/webcams/list: check Mainsail/Fluidd DB.
            try:
                response = requests.get(
                    f"{self.moonraker_url}/server/database/item?namespace=webcams",
                    timeout=2,
                )
                if response.status_code == 200:
                    value = response.json().get('result', {}).get('value', {})
                    if isinstance(value, dict):
                        for cam in value.values():
                            raw = _extract_mjpeg_stream_url(cam)
                            if raw:
                                raw_urls.append(raw)
            except Exception as e:
                logger.debug(f"Could not query Moonraker webcams namespace: {e}")

            try:
                response = requests.get(
                    f"{self.moonraker_url}/server/database/item?namespace=fluidd&key=cameras",
                    timeout=2,
                )
                if response.status_code == 200:
                    cameras = response.json().get('result', {}).get('value', [])
                    if isinstance(cameras, list):
                        for cam in cameras:
                            raw = _extract_mjpeg_stream_url(cam)
                            if raw:
                                raw_urls.append(raw)
            except Exception as e:
                logger.debug(f"Could not query Fluidd cameras namespace: {e}")

        candidates = []
        for raw in raw_urls:
            normalized = normalize_stream_url(raw, local_ip)
            if normalized and normalized not in candidates:
                candidates.append(normalized)
        return candidates

    def resolve_cam_url(self, local_ip):
        """Resolve a reachable same-LAN MJPEG stream URL for Polar Cloud hello `camUrl`."""
        if not _is_routable_lan_ip(local_ip):
            return None

        override = self.config.get(
            'polar_cloud', 'camera_stream_url', fallback=''
        ).strip()
        if override:
            return normalize_stream_url(override, local_ip)

        self.ensure_mjpg_stream()

        candidates = self._moonraker_stream_candidates(local_ip)
        for fallback in (
            f"http://{local_ip}/webcam/?action=stream",
            f"http://{local_ip}:{MJPG_PORT}/?action=stream",
        ):
            if fallback not in candidates:
                candidates.append(fallback)

        for url in candidates:
            if self._probe_mjpeg_stream(url):
                logger.info(f"Resolved LAN camera stream URL: {url}")
                return url

        logger.debug("No reachable LAN MJPEG stream URL found for hello camUrl")
        return None

    def resize_image_ffmpeg(self, image_data, max_size):
        """Resize image using ffmpeg when PIL is not available"""
        import subprocess
        import tempfile
        import os

        # Use cached ffmpeg path and environment if available
        if hasattr(self, '_ffmpeg_cache') and self._ffmpeg_cache.get('cmd'):
            ffmpeg_cmd = self._ffmpeg_cache['cmd']
            ffmpeg_env = self._ffmpeg_cache['env']
        else:
            # Set up environment with library paths for embedded systems
            ffmpeg_env = os.environ.copy()
            ld_path = ffmpeg_env.get('LD_LIBRARY_PATH', '')
            # Add Anycubic Kobra S1 ffmpeg library path
            if '/ac_lib/lib/third_lib' not in ld_path:
                ffmpeg_env['LD_LIBRARY_PATH'] = '/ac_lib/lib/third_lib:' + ld_path

            # Find ffmpeg - check common embedded system paths
            ffmpeg_paths = [
                '/ac_lib/lib/third_bin/ffmpeg',  # Anycubic Kobra S1
                '/usr/bin/ffmpeg',
                '/usr/local/bin/ffmpeg',
                'ffmpeg'
            ]

            ffmpeg_cmd = None
            for path in ffmpeg_paths:
                try:
                    result = subprocess.run([path, '-version'], capture_output=True, timeout=5, env=ffmpeg_env)
                    if result.returncode == 0:
                        ffmpeg_cmd = path
                        logger.debug(f"Found ffmpeg at: {path}")
                        break
                except:
                    continue

            # Cache the result (even if None, to avoid repeated searches)
            self._ffmpeg_cache = {'cmd': ffmpeg_cmd, 'env': ffmpeg_env}

        if not ffmpeg_cmd:
            if not self._warned_no_resizer:
                self._warned_no_resizer = True
                logger.warning(f"Neither PIL nor ffmpeg is available, so webcam images larger than "
                               f"{max_size} bytes are uploaded without resizing")
            return image_data

        try:
            # Create temp files for input/output
            with tempfile.NamedTemporaryFile(suffix='.jpg', delete=False) as f_in:
                f_in.write(image_data)
                input_path = f_in.name

            # Try different quality levels to get under max_size
            # Note: ffmpeg -q:v uses 2-31 scale where lower = better quality
            # Start with quality 5 (~JPEG 80) and go down to 31 (lowest quality)
            for quality in [5, 10, 15, 20, 25, 31]:
                output_path = input_path + f'.q{quality}.jpg'
                try:
                    # Use ffmpeg to re-encode JPEG with lower quality
                    result = subprocess.run([
                        ffmpeg_cmd, '-y', '-i', input_path,
                        '-q:v', str(quality),  # Lower = better quality, 2-31 range
                        output_path
                    ], capture_output=True, timeout=30, env=ffmpeg_env)

                    if result.returncode == 0 and os.path.exists(output_path):
                        with open(output_path, 'rb') as f:
                            compressed_data = f.read()

                        os.unlink(output_path)

                        if len(compressed_data) <= max_size:
                            logger.debug(f"Compressed image to {len(compressed_data)} bytes with ffmpeg quality={quality}")
                            os.unlink(input_path)
                            return compressed_data
                except Exception as e:
                    logger.debug(f"ffmpeg compression attempt failed: {e}")
                    if os.path.exists(output_path):
                        os.unlink(output_path)

            # Try scaling down if quality reduction wasn't enough
            for scale in ['640:480', '480:360', '320:240']:
                output_path = input_path + f'.scaled.jpg'
                try:
                    result = subprocess.run([
                        ffmpeg_cmd, '-y', '-i', input_path,
                        '-vf', f'scale={scale}',
                        '-q:v', '10',
                        output_path
                    ], capture_output=True, timeout=30, env=ffmpeg_env)

                    if result.returncode == 0 and os.path.exists(output_path):
                        with open(output_path, 'rb') as f:
                            compressed_data = f.read()

                        os.unlink(output_path)

                        if len(compressed_data) <= max_size:
                            logger.debug(f"Scaled image to {scale}, size={len(compressed_data)} bytes")
                            os.unlink(input_path)
                            return compressed_data
                except Exception as e:
                    logger.debug(f"ffmpeg scaling attempt failed: {e}")
                    if os.path.exists(output_path):
                        os.unlink(output_path)

            os.unlink(input_path)
            logger.warning("Could not compress image to acceptable size with ffmpeg")
            return image_data

        except Exception as e:
            logger.error(f"Error using ffmpeg for image compression: {e}")
            return image_data

    def resize_image(self, image_data, max_size=None):
        """Resize and transform image to fit within max_size bytes"""
        if not max_size:
            max_size = int(self.config.get('polar_cloud', 'max_image_size', fallback='150000'))

        # Get webcam transform settings
        webcam_settings = self.get_webcam_settings()
        flip_horizontal = webcam_settings['flip_horizontal']
        flip_vertical = webcam_settings['flip_vertical']
        rotation = webcam_settings['rotation']
        needs_transform = flip_horizontal or flip_vertical or rotation

        # If image is already small enough and no transforms needed, return as-is
        if len(image_data) <= max_size and not needs_transform:
            return image_data

        # Try PIL first if available
        if not HAS_PIL:
            # Fall back to ffmpeg-based compression (note: ffmpeg path doesn't apply transforms yet)
            if needs_transform:
                logger.warning("Image transforms required but PIL not available - image may be incorrectly oriented")
            return self.resize_image_ffmpeg(image_data, max_size)

        try:
            image = Image.open(io.BytesIO(image_data))

            if image.mode != 'RGB':
                image = image.convert('RGB')

            # Apply transforms
            if flip_horizontal:
                image = image.transpose(Image.Transpose.FLIP_LEFT_RIGHT)

            if flip_vertical:
                image = image.transpose(Image.Transpose.FLIP_TOP_BOTTOM)

            if rotation == 90:
                image = image.transpose(Image.Transpose.ROTATE_90)
            elif rotation == 180:
                image = image.transpose(Image.Transpose.ROTATE_180)
            elif rotation == 270:
                image = image.transpose(Image.Transpose.ROTATE_270)

            output = io.BytesIO()
            image.save(output, format='JPEG', quality=95, optimize=True)
            if output.tell() <= max_size:
                output.seek(0)
                return output.read()

            for quality in range(80, 10, -10):
                output = io.BytesIO()
                image.save(output, format='JPEG', quality=quality, optimize=True)
                resized_data = output.getvalue()

                if len(resized_data) <= max_size:
                    logger.debug(f"Resized image to {len(resized_data)} bytes with quality {quality}")
                    return resized_data

            width, height = image.size
            for scale in [0.8, 0.6, 0.4, 0.2]:
                new_width = int(width * scale)
                new_height = int(height * scale)
                resized_image = image.resize((new_width, new_height), Image.Resampling.LANCZOS)

                output = io.BytesIO()
                resized_image.save(output, format='JPEG', quality=60, optimize=True)
                resized_data = output.getvalue()

                if len(resized_data) <= max_size:
                    logger.debug(f"Resized image to {new_width}x{new_height} ({len(resized_data)} bytes)")
                    return resized_data

            logger.warning("Could not resize image to acceptable size")
            return image_data[:max_size]

        except Exception as e:
            logger.error(f"Error resizing/transforming image: {e}")
            return image_data

    def request_upload_url(self, upload_type, job_id=None):
        """Request a pre-signed POST URL for uploading images"""
        try:
            if not self.connected or not self.serial_number:
                return None

            request_data = {
                "serialNumber": self.serial_number,
                "method": "post",
                "type": upload_type
            }

            if upload_type in ['printing', 'timelapse'] and job_id:
                request_data["jobId"] = job_id

            self.sio.emit("getUrl", request_data)

            logger.debug(f"Requested upload URL for type: {upload_type}")
            return True
        except Exception as e:
            logger.error(f"Error requesting upload URL: {e}")
            return False

    def upload_image_to_cloud(self, image_data, upload_type):
        """Upload image to Polar Cloud using pre-signed URL"""
        try:
            if upload_type not in self.upload_urls:
                logger.warning(f"No upload URL available for type: {upload_type}")
                return False

            url_data = self.upload_urls[upload_type]

            resized_image = self.resize_image(image_data)

            data = url_data.get('fields', {})
            files = {'file': ('image.jpg', resized_image, 'image/jpeg')}

            response = requests.post(url_data['url'], data=data, files=files, timeout=30)

            if response.status_code in [200, 204]:
                logger.info(f"Uploaded {upload_type} image ({len(resized_image)} bytes)")
                return True
            else:
                logger.error(f"Failed to upload image: {response.status_code} - {response.text[:300]}")
                return False

        except Exception as e:
            logger.error(f"Error uploading image: {e}")
            return False

    def handle_image_uploads(self):
        """Handle periodic image uploads based on printer state"""
        try:
            webcam_enabled = self.config.get('polar_cloud', 'webcam_enabled', fallback='true').lower() == 'true'
            if not webcam_enabled:
                return

            status = self.get_printer_status()
            printer_status = status.get("status", self.PSTATE_IDLE)
            current_time = time.time()

            # Use faster upload rate during printing, preparing, or paused states for cloud jobs
            active_states = [self.PSTATE_PRINTING, self.PSTATE_PREPARING, self.PSTATE_PAUSED, self.PSTATE_SERIAL]
            if printer_status in active_states and self.is_printing_cloud_job and self.current_job_id:
                upload_type = "printing"
                interval = self.image_upload_intervals['printing']
            else:
                upload_type = "idle"
                interval = self.image_upload_intervals['idle']

            last_upload = self.last_image_upload.get(upload_type, 0)
            if current_time - last_upload < interval:
                return
            # Count every attempt, not just successes: a failing capture or
            # upload is retried once per interval instead of on every status
            # loop pass, each of which re-captures and re-encodes the image.
            self.last_image_upload[upload_type] = current_time

            image_data = self.capture_webcam_image()
            if not image_data:
                logger.debug("No webcam image captured")
                return

            # For printing uploads, check if job_id has changed and request new URL if needed
            job_id = self.current_job_id if upload_type == "printing" else None
            cached_job_id = self.upload_url_job_id.get(upload_type)

            # Request new URL if we don't have one, or if the job_id changed for printing uploads
            need_new_url = upload_type not in self.upload_urls
            if not need_new_url and self._upload_url_expired(upload_type):
                # Fetch a fresh URL and wait for it below; posting with the
                # expired one fails with S3 403 SignatureDoesNotMatch.
                logger.info(f"Upload URL for {upload_type} has expired, requesting new one")
                need_new_url = True
            if upload_type == "printing" and cached_job_id != job_id:
                need_new_url = True
                if cached_job_id:
                    logger.info(f"Job ID changed from {cached_job_id} to {job_id}, requesting new upload URL")

            if need_new_url:
                # Clear old URL if exists
                if upload_type in self.upload_urls:
                    del self.upload_urls[upload_type]
                logger.info(f"Requesting upload URL for {upload_type}" + (f" (job_id={job_id})" if job_id else ""))
                self.request_upload_url(upload_type, job_id)
                # Wait for async response - check up to 5 seconds
                for _ in range(10):
                    time.sleep(0.5)
                    if upload_type in self.upload_urls:
                        # Track which job_id this URL is for
                        self.upload_url_job_id[upload_type] = job_id
                        break
                else:
                    logger.warning(f"Timeout waiting for upload URL for {upload_type}")
                    return

            self.upload_image_to_cloud(image_data, upload_type)

        except Exception as e:
            logger.error(f"Error handling image uploads: {e}")

    def _upload_url_expired(self, upload_type):
        """True if the cached upload URL expires within the next 30 seconds."""
        expires = self.upload_urls.get(upload_type, {}).get('expires')
        received = self.upload_url_received_time.get(upload_type)
        if not expires or received is None:
            return False
        try:
            return time.time() - received >= float(expires) - 30
        except (TypeError, ValueError):
            return False

    def get_public_key_pem(self):
        """Get the public key in PEM format, supporting both cryptography and rsa libraries."""
        if HAS_CRYPTOGRAPHY and not getattr(self, '_use_pyrsa', False):
            return self.public_key.public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo
            ).decode('utf-8')
        elif HAS_RSA:
            # pyrsa uses PKCS#1 format
            return self.public_key.save_pkcs1().decode('utf-8')
        else:
            raise RuntimeError("No RSA library available")

    def register_printer(self, username, pin):
        """Register printer with Polar Cloud"""
        try:
            public_key_pem = self.get_public_key_pem()

            mfg_code = self.config.get('polar_cloud', 'manufacturer', fallback='kl')

            registration_data = {
                "mfg": mfg_code,
                "email": username,
                "pin": pin,
                "publicKey": public_key_pem,
                "mfgSn": "1234567890",
                "myInfo": {
                    "MAC": self.get_mac_address()
                },
            }

            self.sio.emit("register", registration_data)
            logger.info(f"Registration request sent to Polar Cloud with {mfg_code} client identifier")
            return True
        except Exception as e:
            logger.error(f"Error registering printer: {e}")

        return False

    def send_hello(self):
        """Send hello message to Polar Cloud"""
        try:
            if not self.challenge:
                logger.error("Cannot send hello: no challenge received")
                return

            webcam_enabled = self.config.get('polar_cloud', 'webcam_enabled', fallback='true').lower() == 'true'
            webcam_settings = self.get_webcam_settings()
            mfg_code = self.config.get('polar_cloud', 'manufacturer', fallback='kl')
            local_ip = self.get_ip_address()
            cam_url = self.resolve_cam_url(local_ip) if webcam_enabled else None

            # Sign the challenge with RSA
            signature = self.sign_challenge(self.challenge)

            hello_data = {
                "serialNumber": self.serial_number,
                "protocol": "2",
                "MAC": self.get_mac_address(),
                "localIP": local_ip,
                "signature": base64.b64encode(signature).decode('utf-8'),
                "mfgSn": f"{mfg_code.upper()}-" + self.get_mac_address().replace(":", ""),
                "printerMake": self.config.get('polar_cloud', 'printer_type', fallback='Cartesian'),
                "version": self.running_version,
                "camOff": 0 if webcam_enabled else 1,
                "rotateImg": 1 if webcam_settings.get('rotation', 0) != 0 else 0,
                "transformImg": 1 if (webcam_settings.get('flip_horizontal', False) or webcam_settings.get('flip_vertical', False)) else 0
            }
            if cam_url:
                hello_data["camUrl"] = cam_url

            self.sio.emit("hello", hello_data)
            self.hello_sent = True
            if cam_url:
                logger.info(f"Hello message sent to Polar Cloud (camUrl={cam_url})")
            else:
                logger.info("Hello message sent to Polar Cloud")
        except Exception as e:
            logger.error(f"Error sending hello: {e}")

    def _has_status_changed(self, old_status, new_status):
        """Check if the new status differs meaningfully from the last sent status.

        Compares key fields and uses a temperature threshold to filter sensor noise.
        Returns True if a heartbeat is due (no send in _max_status_silence seconds).
        """
        # Heartbeat: force-send if enough time has passed
        if time.time() - self._last_sent_time >= self._max_status_silence:
            return True

        # Status code change (state transition — most important)
        if old_status.get('status') != new_status.get('status'):
            return True

        # Job ID change
        if old_status.get('jobId') != new_status.get('jobId'):
            return True

        # Progress change
        if old_status.get('progressDetail') != new_status.get('progressDetail'):
            return True

        # Estimated time change
        if old_status.get('estimatedTime') != new_status.get('estimatedTime'):
            return True

        # Filament used change
        if old_status.get('filamentUsed') != new_status.get('filamentUsed'):
            return True

        # Temperature changes with threshold to filter sensor noise
        for key in ('tool0', 'tool1', 'bed', 'targetTool0', 'targetTool1', 'targetBed',
                     'chamber', 'targetChamber'):
            old_val = float(old_status.get(key, 0) or 0)
            new_val = float(new_status.get(key, 0) or 0)
            if abs(old_val - new_val) >= self._temp_change_threshold:
                return True

        return False

    def send_status(self):
        """Send printer status to Polar Cloud with change detection.

        Only emits when something meaningful has changed or a 60-second
        heartbeat interval has elapsed. Reduces redundant network traffic
        by ~83% for idle printers while keeping Polar Cloud up to date.
        """
        try:
            status = self.get_printer_status()

            # Change detection: skip if nothing meaningful changed
            if self._last_sent_status is not None and not self._has_status_changed(self._last_sent_status, status):
                logger.debug("Change detection: skipping status update (no meaningful change)")
                return

            current_status_code = status.get("status", self.PSTATE_IDLE)
            self.sio.emit("status", status)
            self._last_sent_status = status.copy()
            self._last_sent_time = time.time()

            if current_status_code in [self.PSTATE_PRINTING, self.PSTATE_SERIAL, self.PSTATE_PAUSED, self.PSTATE_PREPARING, self.PSTATE_CANCELLING]:
                logger.info(f"Status sent: state={current_status_code}, tool0={status.get('tool0')}, bed={status.get('bed')}")
            else:
                logger.info(f"Status sent: state={current_status_code}")

            self.last_status = status.copy()
        except Exception as e:
            logger.error(f"Error sending status: {e}")

    def handle_message(self, data):
        """Handle incoming message from Polar Cloud (legacy support)"""
        try:
            logger.debug(f"Received legacy message: {data}")

            if isinstance(data, dict):
                if "welcome" in data:
                    self.sio.emit('welcome', data["welcome"])
                elif "registerResponse" in data:
                    self.sio.emit('registerResponse', data["registerResponse"])
                elif "helloResponse" in data:
                    self.sio.emit('helloResponse', data["helloResponse"])
                elif "getUrlResponse" in data:
                    self.sio.emit('getUrlResponse', data["getUrlResponse"])
                elif "print" in data:
                    self.sio.emit('print', data["print"])
                elif "cancel" in data:
                    self.sio.emit('cancel', data["cancel"])
                elif "pause" in data:
                    self.sio.emit('pause', data["pause"])
                elif "resume" in data:
                    self.sio.emit('resume', data["resume"])
                elif "delete" in data:
                    self.sio.emit('delete', data["delete"])
                elif "temperature" in data:
                    self.sio.emit('temperature', data["temperature"])

        except Exception as e:
            logger.error(f"Error handling message: {e}")

    def connect_socketio(self):
        """Connect to Polar Cloud Socket.IO server"""
        # The socketio client's own reconnection thread may already be mid-attempt.
        # Avoid a redundant connect() that would just raise.
        if self.sio.connected:
            self.connected = True
            # We got here without our connect handler running, so nothing armed
            # the handshake watchdog. Arm it, or a stale client would leave us
            # connected-but-unauthenticated forever with nothing to notice.
            if not self.authenticated and self._auth_deadline is None:
                self._auth_deadline = time.time() + self.hello_timeout
            return True

        server_url = self.config.get('polar_cloud', 'server_url', fallback='https://printer4.polar3d.com')

        try:
            self.sio.connect(server_url, transports=['websocket', 'polling'])
            return self.connected
        except Exception as e:
            # When the built-in reconnection is already running, connect() raises
            # "Client is not in a disconnected state". That's benign, so keep it
            # out of the error log to avoid the noise seen during cloud outages.
            msg = str(e).lower()
            if 'disconnected state' in msg or 'already connected' in msg:
                logger.debug(f"Connect skipped, client already (re)connecting: {e}")
            else:
                logger.error(f"Error connecting to Polar Cloud Socket.IO server: {e}")
            self.connected = False
            return False

    def _check_connection_health(self):
        """Watchdog that recovers from connected-but-unauthenticated wedges.

        If the hello handshake never completes within hello_timeout (e.g. the
        cloud drops the response during an outage), force a reconnect so a fresh
        welcome/hello cycle starts instead of sitting idle forever. Also restarts
        the status loop if it has died while we're still authenticated.
        """
        # python-socketio only fires our disconnect handler if it thinks it was
        # connected, so a socket that drops mid-reconnect (or the watchdog's
        # own disconnect below) can leave self.connected stuck at True. The
        # main loop then never reconnects and the agent sits silent and
        # offline. A Sovol on 1.5.3 stayed like that for over a day. Give
        # socketio's own reconnect a moment, then reset our state.
        if self.connected and not self.sio.connected:
            if self._sio_mismatch_since is None:
                self._sio_mismatch_since = time.time()
            elif time.time() - self._sio_mismatch_since > 30:
                logger.warning("Lost the Polar Cloud connection without a disconnect event; reconnecting")
                self._sio_mismatch_since = None
                self._mark_cloud_disconnected()
            return
        self._sio_mismatch_since = None

        if self.authenticated:
            if self._status_thread is None or not self._status_thread.is_alive():
                logger.warning("Status loop not running while authenticated; restarting it")
                self.start_status_loop()
            return

        deadline = self._auth_deadline
        if deadline is not None and time.time() >= deadline:
            logger.warning(
                f"Hello handshake did not complete within {self.hello_timeout}s; "
                "forcing reconnect to recover"
            )
            try:
                # An explicit disconnect does not trigger auto-reconnect, so the
                # main loop reconnects cleanly on its next iteration.
                self.sio.disconnect()
            except Exception as e:
                logger.error(f"Error forcing reconnect during health check: {e}")
            if self.sio.connected:
                logger.warning("Socket.IO client still reports connected after disconnect; "
                               "replacing it")
                self._replace_socketio_client()
            # Don't depend on the disconnect event; it doesn't fire if the
            # socket had already dropped.
            self._mark_cloud_disconnected()

    def _mark_cloud_disconnected(self):
        """Reset connection state so the main loop reconnects (safe to repeat)."""
        self.connected = False
        if self._cloud_down_since is None:
            self._cloud_down_since = time.time()
        self.hello_sent = False
        self.authenticated = False
        self._auth_deadline = None
        self.write_status_file()

    def start_status_loop(self):
        """Start the status loop in a background thread"""
        if self._status_thread is not None and self._status_thread.is_alive():
            logger.debug("Status loop already running")
            return

        logger.info("Starting status loop thread")
        self._status_thread_running = True
        self._status_thread = threading.Thread(target=self._status_loop_worker, daemon=True)
        self._status_thread.start()

    def stop_status_loop(self):
        """Stop the status loop thread"""
        self._status_thread_running = False
        if self._status_thread is not None:
            self._status_thread.join(timeout=5)

    def _status_loop_worker(self):
        """Worker function for status loop thread"""
        consecutive_errors = 0
        while self._status_thread_running and self.running and self.connected and self.hello_sent:
            try:
                self.send_status()
                self.handle_image_uploads()
                self.monitor_print_completion()

                current_time = time.time()
                if current_time - self.last_version_report > 600:  # 10 minutes
                    self.send_version_info()
                    self.last_version_report = current_time

                consecutive_errors = 0
                self._stop_event.wait(self.status_interval)
            except Exception as e:
                consecutive_errors += 1
                backoff = min(consecutive_errors * 5, 60)
                logger.error(f"Error in status loop (attempt {consecutive_errors}, retry in {backoff}s): {e}")
                self._stop_event.wait(backoff)

    def run(self):
        """Main service loop"""
        logger.info("Starting Polar Cloud Service")
        self.ensure_moonraker_service_allowed()
        self.ensure_update_manager_path()
        self.remove_stray_script_copies()
        self.ensure_mjpg_stream()

        while self.running:
            try:
                # Refresh the status file even when no events fire (e.g. during
                # a Moonraker outage) so it never reports days-old state.
                if time.time() - self._last_status_file_write >= 60:
                    self.write_status_file()

                if not self.connected:
                    self.connect_socketio()

                if self.connected:
                    # Wait for events - the sync client handles this internally
                    # Just sleep and let handlers do their work
                    self._check_connection_health()
                    self._stop_event.wait(1)
                else:
                    self._stop_event.wait(5)  # Wait before trying to connect

            except Exception as e:
                logger.error(f"Error in main loop: {e}")
                self._stop_event.wait(5)

    def stop(self):
        """Stop the service (safe to call more than once)"""
        if self._stop_event.is_set():
            return
        logger.info("Stopping Polar Cloud Service")
        self._stop_event.set()
        self.running = False
        self.stop_status_loop()

        # Stop Moonraker WebSocket connection
        if self.moonraker_conn:
            self.moonraker_conn.stop()

    def send_job_completion(self, job_id, state, print_seconds=0, filament_used=0, bytes_read=0, file_size=0):
        """Send job completion notification to Polar Cloud"""
        try:
            if not self.connected or not self.serial_number:
                return False

            status = self.get_printer_status()

            job_data = {
                "serialNumber": self.serial_number,
                "jobId": job_id,
                "state": state,
            }

            if print_seconds > 0:
                job_data["printSeconds"] = print_seconds
            if filament_used > 0:
                job_data["filamentUsed"] = filament_used
            if bytes_read > 0:
                job_data["bytesRead"] = bytes_read
            if file_size > 0:
                job_data["fileSize"] = file_size

            self.sio.emit("job", job_data)

            logger.info(f"Sent job completion for {job_id}: {state}")
            return True
        except Exception as e:
            logger.error(f"Error sending job completion: {e}")
            return False

    def reset_print_state(self):
        """Reset Klipper's print state by sending SDCARD_RESET_FILE command.

        This is necessary on K1/K1C/K1 Max because after a print is cancelled,
        Klipper stays in the 'cancelled' state indefinitely. This command
        resets print_stats to 'standby' so the printer is ready for new jobs.
        """
        try:
            logger.info("Resetting print state with SDCARD_RESET_FILE")
            if self._send_moonraker_command('printer.gcode.script', {'script': 'SDCARD_RESET_FILE'}):
                logger.info("Print state reset successfully")
                return True
            else:
                logger.warning("Failed to reset print state")
                return False
        except Exception as e:
            logger.error(f"Error resetting print state: {e}")
            return False

    def monitor_print_completion(self):
        """Monitor for print completion and send job notifications"""
        try:
            status = self.get_printer_status()
            printer_status = status.get("status", self.PSTATE_IDLE)

            # Log when we have a cloud job in a terminal state
            if printer_status in [self.PSTATE_COMPLETE, self.PSTATE_POSTPROCESSING, self.PSTATE_ERROR, self.PSTATE_CANCELLING]:
                logger.info(f"Terminal state detected: status={printer_status}, is_cloud={self.is_printing_cloud_job}, job_id={self.current_job_id}")

            # Auto-reset for LOCAL jobs stuck in cancelled/complete state
            # This handles jobs cancelled from touchscreen or other non-cloud sources
            if not self.is_printing_cloud_job and printer_status == self.PSTATE_CANCELLING:
                if self._stuck_state_detected_time is None:
                    self._stuck_state_detected_time = time.time()
                    logger.debug("Detected cancelled state for local job, starting timeout")
                elif time.time() - self._stuck_state_detected_time > self._stuck_state_timeout:
                    logger.info("Auto-resetting stuck cancelled state from local job")
                    self.reset_print_state()
                    self._stuck_state_detected_time = None
            elif printer_status not in [self.PSTATE_CANCELLING]:
                # Clear the timer if we're no longer in cancelled state
                self._stuck_state_detected_time = None

            if self.is_printing_cloud_job and self.current_job_id:
                job_progress = self.get_job_progress()

                if printer_status in [self.PSTATE_COMPLETE, self.PSTATE_POSTPROCESSING]:
                    print_seconds = int(status.get("printSeconds", "0"))
                    self.send_job_completion(
                        self.current_job_id,
                        "completed",
                        print_seconds,
                        job_progress['filament_used'],
                        job_progress['bytes_read'],
                        job_progress['file_size']
                    )

                    # Reset Klipper's print state so it doesn't stay stuck in 'complete'
                    self.reset_print_state()

                    self.is_printing_cloud_job = False
                    self.current_job_id = None
                    self.job_start_time = None
                    self.current_stl_file = None
                    self.current_config_file = None
                    self.job_is_preparing = False

                elif printer_status in [self.PSTATE_ERROR, self.PSTATE_CANCELLING]:
                    # Error or cancelled state - job failed/canceled
                    print_seconds = int(status.get("printSeconds", "0"))
                    logger.info(f"Job {self.current_job_id} canceled/failed (status={printer_status})")
                    self.send_job_completion(
                        self.current_job_id,
                        "canceled",
                        print_seconds,
                        job_progress['filament_used'],
                        job_progress['bytes_read'],
                        job_progress['file_size']
                    )

                    # Reset Klipper's print state so it doesn't stay stuck in 'cancelled'
                    # This is especially important for K1/K1C which stays in cancelled state
                    self.reset_print_state()

                    self.is_printing_cloud_job = False
                    self.current_job_id = None
                    self.job_start_time = None
                    self.current_stl_file = None
                    self.current_config_file = None
                    self.job_is_preparing = False

                elif printer_status == self.PSTATE_IDLE:
                    # Only consider it canceled if we've been printing for a while
                    # This avoids false cancellation during job startup
                    print_seconds = int(status.get("printSeconds", "0"))
                    if print_seconds > 5:  # Only cancel if we actually printed something
                        logger.info(f"Job {self.current_job_id} appears canceled (idle after {print_seconds}s of printing)")
                        self.send_job_completion(
                            self.current_job_id,
                            "canceled",
                            print_seconds,
                            job_progress['filament_used'],
                            job_progress['bytes_read'],
                            job_progress['file_size']
                        )

                        self.is_printing_cloud_job = False
                        self.current_job_id = None
                        self.job_start_time = None
                        self.current_stl_file = None
                        self.current_config_file = None
                        self.job_is_preparing = False

        except Exception as e:
            logger.error(f"Error monitoring print completion: {e}")

    def execute_print_command(self, print_data):
        """Execute print command via Moonraker API"""
        try:
            job_id = print_data.get("jobId")
            gcode_file = print_data.get("gcodeFile")
            stl_file = print_data.get("stlFile")
            config_file = print_data.get("configFile")
            job_name = print_data.get("jobName")

            # Log full print_data to see all available fields
            logger.info(f"Print command data: {print_data}")

            self.current_stl_file = stl_file
            self.current_config_file = config_file

            logger.info(f"Executing print command for job {job_id} ({job_name})")

            if gcode_file:
                self.current_job_id = job_id
                self.is_printing_cloud_job = True
                self.job_is_preparing = True

                self.job_start_time = datetime.now().isoformat() + 'Z'

                logger.info(f"Downloading gcode file: {gcode_file}")

                response = requests.get(gcode_file, timeout=30)
                if response.status_code == 200:
                    # Use job name if available, otherwise fall back to job_id
                    # Sanitize job name for filesystem (remove special chars)
                    if job_name:
                        safe_name = "".join(c for c in job_name if c.isalnum() or c in ' _-').strip()
                        safe_name = safe_name.replace(' ', '_')
                        filename = f"{safe_name}_cloud_{job_id}.gcode"
                    else:
                        filename = f"polar_cloud_{job_id}.gcode"
                    filepath = os.path.join(PRINTER_DATA_PATH, f"gcodes/{filename}")

                    with open(filepath, 'wb') as f:
                        f.write(response.content)

                    logger.info(f"Downloaded gcode file to {filepath}")

                    if self._send_moonraker_command('printer.print.start', {'filename': filename}):
                        self.is_printing_cloud_job = True
                        self.current_job_id = job_id
                        self.job_is_preparing = False
                        self.job_start_time = time.time()
                        logger.info(f"Started printing cloud job {job_id}")
                    else:
                        logger.error("Failed to start print")
                else:
                    logger.error(f"Failed to download gcode file: {response.status_code}")

            elif stl_file:
                logger.info("STL file printing not yet implemented")
            else:
                logger.warning("No gcode or STL file provided in print command")

        except Exception as e:
            logger.error(f"Error executing print command: {e}")

    def _send_moonraker_command(self, method, params=None, timeout=10):
        """Send a command to Moonraker via WebSocket or HTTP fallback.

        Returns True on success, False on failure.
        """
        # Try WebSocket first
        if self.moonraker_conn and self.moonraker_conn.connected:
            response = self.moonraker_conn.send_request_sync(method, params, timeout=timeout)
            if response is not None:
                if 'error' in response:
                    logger.error(f"Moonraker command {method} failed: {response['error']}")
                    return False
                return True

        # Fall back to HTTP
        # Map JSON-RPC methods to HTTP endpoints
        http_map = {
            'printer.print.cancel': ('POST', '/printer/print/cancel'),
            'printer.print.pause': ('POST', '/printer/print/pause'),
            'printer.print.resume': ('POST', '/printer/print/resume'),
            'printer.print.start': ('POST', '/printer/print/start'),
            'printer.gcode.script': ('POST', '/printer/gcode/script'),
        }

        if method in http_map:
            http_method, endpoint = http_map[method]
            try:
                if http_method == 'POST':
                    response = requests.post(
                        f"{self.moonraker_url}{endpoint}",
                        json=params,
                        timeout=timeout
                    )
                    return response.status_code == 200
            except Exception as e:
                logger.error(f"HTTP fallback for {method} failed: {e}")

        return False

    def execute_cancel_command(self):
        """Execute cancel command via Moonraker API"""
        try:
            if self.is_printing_cloud_job and self.current_job_id:
                self.job_is_cancelling = True

            if self._send_moonraker_command('printer.print.cancel'):
                logger.info("Print cancelled successfully")

                if self.is_printing_cloud_job and self.current_job_id:
                    self.send_job_completion(self.current_job_id, "canceled")
                    self.is_printing_cloud_job = False
                    self.current_job_id = None
                    self.job_start_time = None
                    self.current_stl_file = None
                    self.current_config_file = None
                    self.job_is_preparing = False
                    self.job_is_cancelling = False
                self.job_is_preparing = False
            else:
                logger.error("Failed to cancel print")
                self.job_is_cancelling = False
                self.job_is_preparing = False
        except Exception as e:
            logger.error(f"Error executing cancel command: {e}")
            self.job_is_cancelling = False

    def execute_pause_command(self):
        """Execute pause command via Moonraker API"""
        try:
            if self._send_moonraker_command('printer.print.pause'):
                logger.info("Print paused successfully")
            else:
                logger.error("Failed to pause print")
        except Exception as e:
            logger.error(f"Error executing pause command: {e}")

    def execute_resume_command(self):
        """Execute resume command via Moonraker API"""
        try:
            if self._send_moonraker_command('printer.print.resume'):
                logger.info("Print resumed successfully")
            else:
                logger.error("Failed to resume print")
        except Exception as e:
            logger.error(f"Error executing resume command: {e}")

    def execute_update_command(self):
        """Execute update command - pull latest code and restart service"""
        try:
            self.current_status_override = self.PSTATE_UPDATING
            logger.info("Starting software update...")

            repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

            result = subprocess.run(
                ["git", "pull"],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                timeout=60
            )

            if result.returncode == 0:
                logger.info(f"Git pull successful: {result.stdout}")

                version_result = subprocess.run(
                    ["git", "describe", "--tags", "--abbrev=0"],
                    cwd=repo_dir,
                    capture_output=True,
                    text=True,
                    timeout=10
                )

                if version_result.returncode == 0:
                    new_version = version_result.stdout.strip()
                    if new_version.startswith('v'):
                        new_version = new_version[1:]
                    self.running_version = new_version
                    logger.info(f"Updated to version: {self.running_version}")

                self._restart_self()

            else:
                logger.error(f"Git pull failed: {result.stderr}")

        except subprocess.TimeoutExpired:
            logger.error("Update command timed out")
        except Exception as e:
            logger.error(f"Error executing update command: {e}")
        finally:
            self.current_status_override = None

    def _restart_self(self):
        """Restart the service so it runs the newly pulled code.

        sudo can't work here: the systemd unit sets NoNewPrivileges, and
        most users' sudo needs a password. Ask Moonraker first (allowed via
        moonraker.asvc), then the K1 init.d script, then exit and let
        systemd's Restart=always start us again.
        """
        try:
            response = requests.post(f"{self.moonraker_url}/machine/services/restart",
                                     params={"service": "polar_cloud"}, timeout=30)
            if response.status_code == 200:
                logger.info("Service restart requested from Moonraker")
                return
            logger.info(f"Moonraker could not restart polar_cloud: {response.text[:200]}")
        except requests.RequestException as e:
            logger.info(f"Moonraker could not restart polar_cloud: {e}")

        if os.path.isfile("/etc/init.d/S99polar_cloud"):
            subprocess.run(["/etc/init.d/S99polar_cloud", "restart"], timeout=30)
            logger.info("Service restart initiated via init.d")
        elif os.environ.get("INVOCATION_ID"):
            logger.info("Exiting so systemd restarts the service on the new code")
            logging.shutdown()
            os._exit(0)
        else:
            logger.warning("Could not restart the service automatically; restart it to run the update")

    def execute_delete_command(self):
        """Execute delete command - reset printer to unregistered state"""
        try:
            self.execute_cancel_command()

            if 'polar_cloud' in self.config:
                if 'serial_number' in self.config['polar_cloud']:
                    del self.config['polar_cloud']['serial_number']
                self.save_config()

            self.serial_number = None
            self.is_printing_cloud_job = False
            self.current_job_id = None
            self.job_start_time = None
            self.current_stl_file = None
            self.current_config_file = None
            self.job_is_preparing = False
            self.hello_sent = False

            self.upload_urls.clear()
            self.upload_url_job_id.clear()

            logger.info("Printer reset to unregistered state")

            if self.connected:
                self.sio.disconnect()

            return True
        except Exception as e:
            logger.error(f"Error executing delete command: {e}")
            return False

    def execute_temperature_command(self, temp_data):
        """Execute temperature command via Moonraker API"""
        try:
            if 'tool0' in temp_data:
                temp = temp_data['tool0']
                script = f"SET_HEATER_TEMPERATURE HEATER=extruder TARGET={temp}"
                if self._send_moonraker_command('printer.gcode.script', {'script': script}):
                    logger.info(f"Set extruder temperature to {temp}°C")
                else:
                    logger.error("Failed to set extruder temperature")

            if 'bed' in temp_data:
                temp = temp_data['bed']
                script = f"SET_HEATER_TEMPERATURE HEATER=heater_bed TARGET={temp}"
                if self._send_moonraker_command('printer.gcode.script', {'script': script}):
                    logger.info(f"Set bed temperature to {temp}°C")
                else:
                    logger.error("Failed to set bed temperature")

        except Exception as e:
            logger.error(f"Error executing temperature command: {e}")


# Global flag for shutdown
_shutdown_requested = False

def sync_web_interface():
    """Refresh the served copy of the web UI from the source file.

    Installers copy src/polar_cloud_web.html to web/index.html once, and
    updates only pull src/, so without this the served page would stay at
    whatever version was first installed.

    Also make the page readable by nginx's worker user. K1 root shells use
    umask 077, so the installer's copy came out 0600 and nginx returned 403
    for /polar-cloud/; writing in place below would keep that mode.
    """
    src_dir = os.path.dirname(os.path.abspath(__file__))
    source = os.path.join(src_dir, 'polar_cloud_web.html')
    target = os.path.join(os.path.dirname(src_dir), 'web', 'index.html')
    if not (os.path.isfile(source) and os.path.isfile(target)):
        return
    # Add read (and, for the directory, search) for everyone; never remove bits
    for path, needed in ((os.path.dirname(target), 0o555), (target, 0o444)):
        try:
            mode = os.stat(path).st_mode
            if mode & needed != needed:
                os.chmod(path, mode | needed)
                logger.info(f"Made {path} readable by the web server")
        except OSError as e:
            logger.warning(f"Could not make {path} readable by the web server: {e}")
    try:
        with open(source, 'rb') as f:
            new = f.read()
        with open(target, 'rb') as f:
            if f.read() == new:
                return
        with open(target, 'wb') as f:
            f.write(new)
        logger.info("Updated web interface")
    except OSError as e:
        logger.warning(f"Could not update web interface: {e}")


def main():
    """Main entry point"""
    global _shutdown_requested

    sync_web_interface()

    # Create and run service
    service = PolarCloudService()

    # Set up signal handlers for graceful shutdown
    def shutdown_handler(signum, frame):
        global _shutdown_requested
        logger.info(f"Received signal {signum}, shutting down...")
        _shutdown_requested = True
        service.stop()

    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGTERM, shutdown_handler)

    try:
        service.run()
    except KeyboardInterrupt:
        logger.info("Received keyboard interrupt, shutting down...")
    finally:
        service.stop()
        if service.connected:
            try:
                service.sio.disconnect()
            except Exception as e:
                logger.debug(f"Disconnect error: {e}")
        logger.info("Shutdown complete")

if __name__ == "__main__":
    main()
