import configparser
import logging
import logging.handlers
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

# Allow running unit tests on machines without the printer runtime venv installed.
if 'requests' not in sys.modules:
    try:
        import requests as _requests  # noqa: F401
    except ImportError:
        _fake_requests = types.ModuleType('requests')

        class _RequestException(Exception):
            pass

        class _ConnectionError(_RequestException):
            pass

        _fake_requests.RequestException = _RequestException
        _fake_requests.ConnectionError = _ConnectionError
        _fake_requests.get = MagicMock()
        sys.modules['requests'] = _fake_requests

if 'socketio' not in sys.modules:
    try:
        import socketio as _socketio  # noqa: F401
    except ImportError:
        _fake_socketio = types.ModuleType('socketio')
        _fake_socketio.Client = MagicMock
        sys.modules['socketio'] = _fake_socketio

with patch.object(
    logging.handlers,
    'RotatingFileHandler',
    side_effect=lambda *a, **kw: logging.NullHandler(),
):
    import polar_cloud


class _FakeStreamResponse:
    def __init__(self, status_code=200, content_type='multipart/x-mixed-replace;boundary=frame'):
        self.status_code = status_code
        self.headers = {'Content-Type': content_type}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeJsonResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class NormalizeStreamUrlTests(unittest.TestCase):
    def test_relative_paths_resolve_against_local_ip(self):
        self.assertEqual(
            polar_cloud.normalize_stream_url('/webcam/?action=stream', '192.168.2.110'),
            'http://192.168.2.110/webcam/?action=stream',
        )
        self.assertEqual(
            polar_cloud.normalize_stream_url('webcam/?action=stream', '192.168.2.110'),
            'http://192.168.2.110/webcam/?action=stream',
        )

    def test_loopback_hosts_rewritten_to_local_ip(self):
        self.assertEqual(
            polar_cloud.normalize_stream_url('http://localhost:8080/?action=stream', '192.168.2.110'),
            'http://192.168.2.110:8080/?action=stream',
        )
        self.assertEqual(
            polar_cloud.normalize_stream_url('http://127.0.0.1:8080/?action=stream', '192.168.2.110'),
            'http://192.168.2.110:8080/?action=stream',
        )
        self.assertEqual(
            polar_cloud.normalize_stream_url('http://[::1]:8080/stream', '192.168.2.110'),
            'http://192.168.2.110:8080/stream',
        )

    def test_explicit_lan_url_preserved(self):
        self.assertEqual(
            polar_cloud.normalize_stream_url('http://192.168.2.150:8081/?action=stream', '192.168.2.110'),
            'http://192.168.2.150:8081/?action=stream',
        )

    def test_rejects_non_http_and_non_routable_ip(self):
        self.assertIsNone(polar_cloud.normalize_stream_url('rtsp://192.168.2.110/live', '192.168.2.110'))
        self.assertIsNone(polar_cloud.normalize_stream_url('ws://192.168.2.110/ws', '192.168.2.110'))
        self.assertIsNone(polar_cloud.normalize_stream_url('/webcam/?action=stream', '127.0.0.1'))
        self.assertIsNone(polar_cloud.normalize_stream_url('/webcam/?action=stream', '0.0.0.0'))
        self.assertIsNone(polar_cloud.normalize_stream_url('', '192.168.2.110'))


class ExtractMjpegWebcamTests(unittest.TestCase):
    def test_filters_disabled_and_non_mjpeg_services(self):
        self.assertIsNone(polar_cloud._extract_mjpeg_stream_url({
            'enabled': False,
            'service': 'mjpegstreamer',
            'stream_url': '/webcam/?action=stream',
        }))
        self.assertIsNone(polar_cloud._extract_mjpeg_stream_url({
            'enabled': True,
            'service': 'webrtc-camerastreamer',
            'stream_url': '/webcam/webrtc',
        }))
        self.assertIsNone(polar_cloud._extract_mjpeg_stream_url({
            'enabled': True,
            'service': 'hlsstream',
            'stream_url': '/webcam/hls/stream.m3u8',
        }))

    def test_accepts_mjpeg_and_legacy_urlstream(self):
        self.assertEqual(
            polar_cloud._extract_mjpeg_stream_url({
                'enabled': True,
                'service': 'mjpegstreamer-adaptive',
                'stream_url': '/webcam/?action=stream',
            }),
            '/webcam/?action=stream',
        )
        self.assertEqual(
            polar_cloud._extract_mjpeg_stream_url({
                'urlStream': 'http://localhost:8080/?action=stream',
            }),
            'http://localhost:8080/?action=stream',
        )


class ResolveCamUrlAndHelloTests(unittest.TestCase):
    def _make_service(self, config_values=None):
        service = object.__new__(polar_cloud.PolarCloudService)
        cfg = configparser.ConfigParser()
        cfg['polar_cloud'] = {
            'webcam_enabled': 'true',
            'manufacturer': 'CR',
            'printer_type': 'Creality K1C',
        }
        if config_values:
            cfg['polar_cloud'].update(config_values)
        service.config = cfg
        service.moonraker_url = 'http://localhost:7125'
        service.serial_number = 'CR000001'
        service.challenge = 'test-challenge'
        service.running_version = '1.7.0'
        service.hello_sent = False
        service.sio = MagicMock()
        service.ensure_mjpg_stream = MagicMock()
        service.get_webcam_settings = MagicMock(return_value={
            'flip_horizontal': False,
            'flip_vertical': False,
            'rotation': 0,
        })
        service.get_mac_address = MagicMock(return_value='fc:ee:28:09:8f:56')
        service.get_ip_address = MagicMock(return_value='192.168.2.110')
        service.sign_challenge = MagicMock(return_value=b'sig-bytes')
        return service

    def test_config_override_wins_without_probing(self):
        service = self._make_service({
            'camera_stream_url': 'http://localhost:8081/?action=stream',
        })
        with patch.object(polar_cloud.requests, 'get') as mock_get:
            url = service.resolve_cam_url('192.168.2.110')
        self.assertEqual(url, 'http://192.168.2.110:8081/?action=stream')
        mock_get.assert_not_called()

    def test_prefers_moonraker_webcam_when_mjpeg(self):
        service = self._make_service()

        def fake_get(url, **kwargs):
            if url.endswith('/server/webcams/list'):
                return _FakeJsonResponse(200, {
                    'result': {
                        'webcams': [
                            {
                                'enabled': True,
                                'service': 'webrtc-go2rtc',
                                'stream_url': '/webrtc',
                            },
                            {
                                'enabled': True,
                                'service': 'mjpegstreamer',
                                'stream_url': '/webcam/?action=stream',
                            },
                        ]
                    }
                })
            if url == 'http://192.168.2.110/webcam/?action=stream':
                return _FakeStreamResponse(200, 'multipart/x-mixed-replace;boundary=boundarydonotcross')
            raise AssertionError(f'Unexpected GET: {url}')

        with patch.object(polar_cloud.requests, 'get', side_effect=fake_get):
            url = service.resolve_cam_url('192.168.2.110')

        self.assertEqual(url, 'http://192.168.2.110/webcam/?action=stream')
        service.ensure_mjpg_stream.assert_called_once()

    def test_rejects_html_spa_and_falls_back_to_port_8080(self):
        service = self._make_service()

        def fake_get(url, **kwargs):
            if ':7125/' in url:
                raise polar_cloud.requests.ConnectionError('Moonraker still booting')
            if url == 'http://192.168.2.110/webcam/?action=stream':
                return _FakeStreamResponse(200, 'text/html; charset=utf-8')
            if url == 'http://192.168.2.110:8080/?action=stream':
                return _FakeStreamResponse(200, 'multipart/x-mixed-replace;boundary=boundarydonotcross')
            raise AssertionError(f'Unexpected GET: {url}')

        with patch.object(polar_cloud.requests, 'get', side_effect=fake_get):
            url = service.resolve_cam_url('192.168.2.110')

        self.assertEqual(url, 'http://192.168.2.110:8080/?action=stream')

    def test_send_hello_includes_cam_url_when_resolved(self):
        service = self._make_service()
        service.resolve_cam_url = MagicMock(return_value='http://192.168.2.110:8080/?action=stream')

        service.send_hello()

        service.sio.emit.assert_called_once()
        event, payload = service.sio.emit.call_args[0]
        self.assertEqual(event, 'hello')
        self.assertEqual(payload['camUrl'], 'http://192.168.2.110:8080/?action=stream')
        self.assertEqual(payload['localIP'], '192.168.2.110')
        self.assertEqual(payload['camOff'], 0)

    def test_send_hello_omits_cam_url_when_webcam_disabled(self):
        service = self._make_service({'webcam_enabled': 'false'})
        service.resolve_cam_url = MagicMock(return_value='http://192.168.2.110:8080/?action=stream')

        service.send_hello()

        event, payload = service.sio.emit.call_args[0]
        self.assertEqual(event, 'hello')
        self.assertNotIn('camUrl', payload)
        self.assertEqual(payload['camOff'], 1)
        service.resolve_cam_url.assert_not_called()

    def test_send_hello_omits_cam_url_when_unresolved(self):
        service = self._make_service()
        service.resolve_cam_url = MagicMock(return_value=None)

        service.send_hello()

        event, payload = service.sio.emit.call_args[0]
        self.assertEqual(event, 'hello')
        self.assertNotIn('camUrl', payload)


if __name__ == '__main__':
    unittest.main()
