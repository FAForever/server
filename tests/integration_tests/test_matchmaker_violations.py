import asyncio
from datetime import datetime, timezone

import pytest

from server.config import config
from tests.utils import fast_forward

from .conftest import connect_and_sign_in, read_until_command
from .fake_game_service import FakeGameService, LaunchOutcome
from .test_game import queue_players_for_matchmaking, start_search
from .test_parties import accept_party_invite, invite_to_party


@pytest.fixture
def failing_launches(fake_game_service: FakeGameService):
    fake_game_service.launch_outcome = LaunchOutcome.FAILURE
    return fake_game_service


async def read_match_cancelled(*protos):
    for proto in protos:
        await read_until_command(proto, "match_cancelled", timeout=30)


@fast_forward(60)
async def test_violation_for_guest_timeout(mocker, lobby_server, failing_launches):
    mock_now = mocker.patch(
        "server.ladder_service.violation_service.datetime_now",
        return_value=datetime(2022, 2, 5, tzinfo=timezone.utc)
    )
    # Only the guest fails to reach the game lobby
    failing_launches.failed_player_ids = {
        await failing_launches.player_id("ladder2")
    }
    _, host, guest_id, guest = await queue_players_for_matchmaking(lobby_server)

    await read_match_cancelled(host, guest)

    # Second time searching there is no ban
    await start_search(host)
    await start_search(guest)
    await read_match_cancelled(host, guest)

    # Third time searching there is a short ban
    await guest.send_message({
        "command": "game_matchmaking",
        "state": "start",
        "queue_name": "ladder1v1"
    })

    msg = await read_until_command(guest, "search_timeout")
    assert msg == {
        "command": "search_timeout",
        "timeouts": [{
            "player": guest_id,
            "expires_at": "2022-02-05T00:10:00+00:00"
        }]
    }

    # The host was never at fault
    await start_search(host)

    mock_now.return_value = datetime(2022, 2, 5, 0, 10, tzinfo=timezone.utc)
    await asyncio.sleep(1)

    # Third successful search
    await start_search(guest)
    await read_match_cancelled(host, guest)

    # Fourth time searching there is a long ban
    await guest.send_message({
        "command": "game_matchmaking",
        "state": "start",
        "queue_name": "ladder1v1"
    })

    msg = await read_until_command(guest, "search_timeout")
    assert msg == {
        "command": "search_timeout",
        "timeouts": [{
            "player": guest_id,
            "expires_at": "2022-02-05T00:40:00+00:00"
        }]
    }

    await start_search(host)

    mock_now.return_value = datetime(2022, 2, 5, 0, 40, tzinfo=timezone.utc)
    await asyncio.sleep(1)

    # Fourth successful search
    await start_search(guest)
    await read_match_cancelled(host, guest)

    # Fifth time searching there is a long ban
    await guest.send_message({
        "command": "game_matchmaking",
        "state": "start",
        "queue_name": "ladder1v1"
    })

    msg = await read_until_command(guest, "search_timeout")
    assert msg == {
        "command": "search_timeout",
        "timeouts": [{
            "player": guest_id,
            "expires_at": "2022-02-05T01:10:00+00:00"
        }]
    }

    msg = await read_until_command(guest, "notice")
    assert msg == {
        "command": "notice",
        "style": "info",
        "text": "Player ladder2 is timed out for 30 minutes"
    }


@fast_forward(60)
async def test_violation_persisted_across_logins(
    mocker,
    lobby_server,
    failing_launches,
):
    mocker.patch(
        "server.ladder_service.violation_service.datetime_now",
        return_value=datetime(2022, 2, 5, tzinfo=timezone.utc)
    )
    failing_launches.failed_player_ids = {
        await failing_launches.player_id("ladder1")
    }
    host_id, host, _, guest = await queue_players_for_matchmaking(lobby_server)

    await read_match_cancelled(host, guest)

    # Second time searching there is no ban
    await start_search(host)
    await start_search(guest)
    await read_match_cancelled(host, guest)

    # Third time searching there is a short ban
    await host.send_message({
        "command": "game_matchmaking",
        "state": "start",
        "queue_name": "ladder1v1"
    })

    msg = await read_until_command(host, "search_timeout", timeout=10)
    assert msg == {
        "command": "search_timeout",
        "timeouts": [{
            "player": host_id,
            "expires_at": "2022-02-05T00:10:00+00:00"
        }]
    }

    await host.close()

    _, _, host = await connect_and_sign_in(
        ("ladder1", "ladder1"),
        lobby_server
    )

    # Player should still be banned after re-logging
    await host.send_message({
        "command": "game_matchmaking",
        "state": "start",
        "queue_name": "ladder1v1"
    })

    msg = await read_until_command(host, "search_timeout", timeout=10)
    assert msg == {
        "command": "search_timeout",
        "timeouts": [{
            "player": host_id,
            "expires_at": "2022-02-05T00:10:00+00:00"
        }]
    }


@fast_forward(60)
async def test_violation_persisted_across_parties(
    mocker,
    lobby_server,
    failing_launches,
):
    mocker.patch(
        "server.ladder_service.violation_service.datetime_now",
        return_value=datetime(2022, 2, 5, tzinfo=timezone.utc)
    )
    failing_launches.failed_player_ids = {
        await failing_launches.player_id("ladder1")
    }
    host_id, host, guest_id, guest = await queue_players_for_matchmaking(lobby_server)

    await read_match_cancelled(host, guest)

    # Second time searching there is no ban
    await start_search(host)
    await start_search(guest)
    await read_match_cancelled(host, guest)

    # Third time searching there is a short ban
    await host.send_message({
        "command": "game_matchmaking",
        "state": "start",
        "queue_name": "ladder1v1"
    })

    msg = await read_until_command(host, "search_timeout", timeout=10)
    assert msg == {
        "command": "search_timeout",
        "timeouts": [{
            "player": host_id,
            "expires_at": "2022-02-05T00:10:00+00:00"
        }]
    }

    await invite_to_party(guest, host_id)
    await read_until_command(host, "party_invite", timeout=10)
    await accept_party_invite(host, guest_id)
    await read_until_command(guest, "update_party", timeout=10)

    # Guest should not be able to queue when player in their party has a ban
    await guest.send_message({
        "command": "game_matchmaking",
        "state": "start",
        "queue_name": "tmm2v2"
    })

    msg = await read_until_command(host, "search_timeout", timeout=10)
    assert msg == {
        "command": "search_timeout",
        "timeouts": [{
            "player": host_id,
            "expires_at": "2022-02-05T00:10:00+00:00"
        }]
    }


@fast_forward(60)
async def test_violation_config_disabled(
    mocker,
    monkeypatch,
    lobby_server,
    failing_launches,
):
    monkeypatch.setattr(config, "LADDER_VIOLATIONS_ENABLED", False)
    mocker.patch(
        "server.ladder_service.violation_service.datetime_now",
        return_value=datetime(2022, 2, 5, tzinfo=timezone.utc)
    )
    _, host, _, guest = await queue_players_for_matchmaking(lobby_server)

    # Players never receive a timeout for failing matches
    for _ in range(5):
        await read_match_cancelled(host, guest)
        await start_search(host)
        await start_search(guest)
