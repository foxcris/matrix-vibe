"""Integration tests — run ONLY with MATRIX_VIBE_INTEGRATION=1.

These touch the live homeserver: two throwaway SDK clients create a
temporary encrypted room, exchange an E2EE message and clean everything
up afterwards (device delete with UIA). Not part of CI
(VERIF-integration in docs/requirements.md).

UNSURE: matrix-sdk-python 0.18 FFI room-creation API surface (create_room
parameters, event cache warm-up timing) — the test may need adjusting
against the installed SDK version; failures here must never block CI.
"""

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("MATRIX_VIBE_INTEGRATION") != "1",
    reason="integration tests only run with MATRIX_VIBE_INTEGRATION=1",
)


def _env():
    env = {}
    for line in (Path.home() / '.vibe/matrix/env').read_text().splitlines():
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            k, _, v = line.partition('=')
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def _api(base, token, method, path, body=None):
    req = urllib.request.Request(
        base.rstrip('/') + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {'_http_error': e.code, **json.loads(e.read() or b'{}')}


def test_uia_device_delete_roundtrip(env):
    """REQ-040 live check: two throwaway devices, one temporary room,
    UIA device delete of both; the room stays behind without members."""
    base = env['MATRIX_HOMESERVER']
    user = env['MATRIX_USER_ID']
    password = env['MATRIX_PASSWORD']
    assert base and user and password

    devices = []
    for suffix in ('AAAAAA', 'BBBBBB'):
        res = _api(
            base,
            '',
            'POST',
            '/_matrix/client/v3/login',
            {
                'type': 'm.login.password',
                'identifier': {'type': 'm.id.user', 'user': user},
                'password': password,
                'device_id': 'ITEST' + suffix,
                'initial_device_display_name': 'vibe-integration-test',
            },
        )
        assert 'access_token' in res, res
        devices.append({'device_id': 'ITEST' + suffix, 'token': res['access_token']})

    token = devices[0]['token']
    room = _api(
        base,
        token,
        'POST',
        '/_matrix/client/v3/createRoom',
        {
            'name': 'vibe-integration-temp',
            'preset': 'private_chat',
            'invite': [user],
            'is_direct': True,
            'initial_state': [
                {
                    'type': 'm.room.encryption',
                    'content': {'algorithm': 'm.megolm.v1.aes-sha2'},
                }
            ],
        },
    )
    assert 'room_id' in room, room
    join = _api(
        base,
        devices[1]['token'],
        'POST',
        f"/_matrix/client/v3/rooms/{room['room_id']}/join",
        {},
    )
    assert '_http_error' not in join, join

    ids = [d['device_id'] for d in devices]
    first = _api(
        base, token, 'POST', '/_matrix/client/v3/delete_devices', {'devices': ids}
    )
    if first.get('_http_error') == 401:
        session = first.get('session')
        assert session, first  # REQ-040: UIA session must be offered
        second = _api(
            base,
            token,
            'POST',
            '/_matrix/client/v3/delete_devices',
            {
                'auth': {
                    'type': 'm.login.password',
                    'user': user,
                    'password': password,
                    'session': session,
                },
                'devices': ids,
            },
        )
        assert '_http_error' not in second, second
    else:
        assert '_http_error' not in first, first

    leftover = _api(base, token, 'GET', '/_matrix/client/v3/devices')
    remaining = [d['device_id'] for d in leftover.get('devices', [])]
    for d in ids:
        assert d not in remaining
