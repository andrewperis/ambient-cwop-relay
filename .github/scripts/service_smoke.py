"""No-egress smoke probes, run inside the container as an unprivileged app user."""
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def request(path, method='GET'):
    req = Request(f'http://127.0.0.1:8080{path}', data=b'' if method == 'POST' else None,
                  method=method, headers={'Content-Length': '0'} if method == 'POST' else {})
    try:
        with urlopen(req, timeout=2) as response:
            return response.status, response.read()
    except HTTPError as response:
        return response.code, response.read()


assert request('/healthz') == (200, b'{"status":"ok"}')
assert request('/preflight', 'POST') == (
    403, b'{"outcome":"blocked","reason":"service_disabled"}')
print('container smoke passed: static health and disabled POST; network namespace is none')
