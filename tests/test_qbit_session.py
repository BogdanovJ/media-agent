from unittest.mock import Mock, patch

import pytest
import requests

from app.qbit import Qbit


def response(code, body=None):
    r = Mock(status_code=code, text="Ok.")
    r.json.return_value = body
    if code >= 400:
        r.raise_for_status.side_effect = requests.HTTPError(str(code))
    return r


@pytest.fixture
def client():
    with patch("app.qbit.requests.Session") as session:
        s = session.return_value
        s.post.return_value = response(200)
        yield Qbit("http://q", "user", "pw"), s


def test_read_reauth_once(client):
    q, s = client
    s.request.side_effect = [response(403), response(200, [])]
    assert q.lookup("a"*40) is None
    assert s.post.call_count == 2
    s.request.side_effect = [response(403), response(403)]
    with pytest.raises(requests.HTTPError):
        q.lookup("a"*40)


def test_no_blind_mutation_retry(client):
    q, s = client
    s.request.return_value = response(403)
    with pytest.raises(requests.HTTPError):
        q.remove_record_only("a"*40, confirmed=True)
    assert s.request.call_count == 1
    assert s.request.call_args.kwargs["data"]["deleteFiles"] == "false"


def test_set_location_retries_stale_session(client, tmp_path):
    q, s = client
    location = str(tmp_path.resolve())
    torrent_hash = "a" * 40
    s.request.side_effect = [
        response(403),
        response(200),
        response(200, [{"hash": torrent_hash, "save_path": location}]),
    ]
    live = q.set_location(torrent_hash, location, confirmed=True)
    assert live["save_path"] == location
    # login() uses session.post; setLocation POST is retried once after 403.
    assert s.request.call_count == 3
    assert s.post.call_count >= 2


def test_set_location_waits_until_move_finishes(client, tmp_path):
    q, s = client
    location = str(tmp_path.resolve())
    torrent_hash = "a" * 40
    s.request.side_effect = [
        response(200),
        response(200, [{"hash": torrent_hash, "save_path": location, "state": "moving"}]),
        response(200, [{"hash": torrent_hash, "save_path": location, "state": "stoppedUP"}]),
    ]
    live = q.set_location(torrent_hash, location, confirmed=True, settle_seconds=5)
    assert live["state"] == "stoppedUP"
    assert s.request.call_count == 3


def test_set_location_waits_for_async_save_path(client, tmp_path):
    q, s = client
    location = str(tmp_path.resolve())
    torrent_hash = "a" * 40
    s.request.side_effect = [
        response(200),  # setLocation POST
        response(200, [{"hash": torrent_hash, "save_path": "/old"}]),
        response(200, [{"hash": torrent_hash, "save_path": location}]),
    ]
    live = q.set_location(torrent_hash, location, confirmed=True, settle_seconds=5)
    assert live["save_path"] == location
    assert s.request.call_count == 3


def test_set_location_auth_retry_still_fails_closed(client, tmp_path):
    q, s = client
    s.request.side_effect = [response(403), response(403)]
    with pytest.raises(requests.HTTPError):
        q.set_location("a" * 40, str(tmp_path.resolve()), confirmed=True)
    assert s.request.call_count == 2


@pytest.mark.parametrize("body", [{}, [{"hash": "b"*40}], None])
def test_bad_inventory_is_never_absence(client, body):
    q, s = client
    s.request.return_value = response(200, body)
    with pytest.raises(RuntimeError):
        q.lookup("a"*40)
