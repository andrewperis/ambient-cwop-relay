"""Temporary, LAN-only receiver for Ambient WS-2000 Customized HTTP uploads."""
import argparse
from collections import Counter
from contextlib import nullcontext
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from ipaddress import IPv4Address, ip_address, ip_network
import json
import math
import os
import re
from time import monotonic
from urllib.parse import parse_qsl, urlsplit

MAX_BYTES = 8192
PRIVATE_LAN = tuple(map(ip_network, ('10.0.0.0/8', '172.16.0.0/12',
                                    '192.168.0.0/16', '127.0.0.0/8')))
WIND_KEYS = frozenset(('winddir', 'windspeedmph', 'windgustmph', 'maxdailygust',
                      'windgustdir', 'winddir_avg2m', 'winddir_avg10m',
                      'windspdmph_avg2m', 'windspdmph_avg10m'))
CAPTURE_KEYS = WIND_KEYS | {'tempf', 'humidity'}


def private_address(addr):
    return isinstance(addr, IPv4Address) and any(addr in net for net in PRIVATE_LAN)


def decode_report(encoded):
    pairs = parse_qsl(encoded, max_num_fields=100, keep_blank_values=False,
                      errors='strict')
    params = {}
    for key, value in pairs:
        if key in CAPTURE_KEYS or key == 'dateutc':
            if key in params:
                raise ValueError('duplicate weather field')
            params[key] = value
    try:
        stamp = datetime.fromisoformat(params.get('dateutc', ''))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        stamp = stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        stamp = None
    values = {}
    for key in CAPTURE_KEYS & params.keys():
        try:
            value = float(params[key])
        except ValueError:
            continue
        if math.isfinite(value):
            values[key] = value
    return stamp, values


def decode(encoded):
    stamp, values = decode_report(encoded)
    return stamp, WIND_KEYS & values.keys()


class Audit:
    def __init__(self):
        self.start = monotonic()
        self.fields = Counter()
        self.gaps = Counter()
        self.arrival_gaps = Counter()
        self.last = None
        self.last_arrival = None
        self.records = 0

    def record(self, stamp, wind):
        self.records += 1
        self.fields.update(wind)
        now = monotonic()
        if self.last_arrival is not None:
            self.arrival_gaps[round(now - self.last_arrival)] += 1
        self.last_arrival = now
        if stamp is not None and self.last is not None:
            self.gaps[(stamp - self.last).total_seconds()] += 1
        self.last = stamp

    def report(self):
        return dict(records=self.records, wind_fields=dict(sorted(self.fields.items())),
                    timestamp_gaps_seconds=dict(self.gaps),
                    arrival_gaps_seconds=dict(self.arrival_gaps))


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(3)
        super().setup()

    def log_message(self, *unused):
        pass

    def do_GET(self):
        self.handle_report()

    def do_POST(self):
        self.handle_report()

    def handle_report(self):
        try:
            url = urlsplit(self.path)
            if url.scheme or url.netloc or url.path != self.server.expected_path:
                self.send_error(404)
                return
            if len(url.query) > MAX_BYTES:
                self.send_error(413)
                return
            body = ''
            if self.command == 'POST':
                lengths = self.headers.get_all('Content-Length', [])
                if (self.headers.get_all('Transfer-Encoding') or len(lengths) != 1
                        or not re.fullmatch(r'[0-9]{1,8}', lengths[0])):
                    self.send_error(400)
                    return
                n = int(lengths[0])
                if n + len(url.query) > MAX_BYTES:
                    self.send_error(413)
                    return
                encoded = self.rfile.read(n)
                if len(encoded) != n:
                    self.send_error(400)
                    return
                body = encoded.decode('ascii')
            stamp, values = decode_report('&'.join(x for x in (url.query, body) if x))
            fields = WIND_KEYS & values.keys()
            if not fields:
                self.send_error(422)
                return
        except (ValueError, TimeoutError):
            self.send_error(400)
            return

        if self.server.capture is not None:
            row = dict(station_time_utc=stamp.isoformat() if stamp else None,
                       received_at_utc=datetime.now(timezone.utc).isoformat(), **values)
            self.server.capture.write(json.dumps(row, allow_nan=False, sort_keys=True) + '\n')
        self.server.audit.record(stamp, fields)
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain')
        self.end_headers()
        self.wfile.write(b'success\n')
        print(json.dumps(self.server.audit.report()), flush=True)


class ProbeServer(HTTPServer):
    def __init__(self, address, path, capture=None):
        self.audit = Audit()
        self.expected_path = path
        self.capture = capture
        super().__init__(address, Handler)
        self.timeout = 1

    def verify_request(self, request, client_address):
        return private_address(ip_address(client_address[0]))

    def handle_error(self, request, client_address):
        print('Request failed; no request contents logged.', flush=True)


def open_capture(path):
    # Exclusive creation: do not overwrite, follow symlinks, or expose samples.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    return os.fdopen(fd, 'w', encoding='utf-8', buffering=1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bind', type=ip_address, required=True)
    parser.add_argument('--port', type=int, default=18107)
    parser.add_argument('--path', required=True)
    parser.add_argument('--seconds', type=int, default=420, choices=range(10, 1201), metavar='10..1200')
    parser.add_argument('--capture-jsonl', metavar='NEW_FILE',
                        help='opt in to timestamped, filtered weather values in a new private file')
    args = parser.parse_args()
    if not private_address(args.bind):
        parser.error('bind to a specific RFC 1918 private IPv4 or loopback address')
    if not 1 <= args.port <= 65535:
        parser.error('port must be between 1 and 65535')
    if not re.fullmatch(r'/[A-Za-z0-9_/-]{5,80}', args.path):
        parser.error('use a unique local-only path without the question mark')
    try:
        output = open_capture(args.capture_jsonl) if args.capture_jsonl else nullcontext()
        with output as capture, ProbeServer((str(args.bind), args.port), args.path, capture) as server:
            print('Listening on the selected private IP. Never logs station identifiers or credentials.',
                  flush=True)
            while monotonic() - server.audit.start < args.seconds:
                server.handle_request()
            print(json.dumps(server.audit.report()), flush=True)
    except OSError as error:
        parser.error(f'cannot start or write probe output (OS error {error.errno})')


if __name__ == '__main__':
    main()
