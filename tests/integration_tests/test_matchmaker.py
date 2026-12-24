import asyncio
import math
import re
from collections import deque
from unittest import mock

import pytest
from sqlalchemy import select

from server import config
from server.db.models import matchmaker_queue, matchmaker_queue_game
from tests.utils import fast_forward

from .conftest import connect_and_sign_in, read_until, read_until_command
from .fake_game_service import FakeGameService, LaunchOutcome
from .test_game import (
    queue_player_for_matchmaking,
    queue_players_for_matchmaking,
    queue_temp_players_for_matchmaking,
    start_search
)


async def read_queue_notice(proto, timeout=10):
    """Read the notice explaining why the player couldn't join a queue."""
    return await read_until(
        proto,
        lambda msg: (
            msg["command"] == "notice"
            and msg["text"].startswith("Unable to join")
        ),
        timeout=timeout,
    )


async def wait_for_matchmaker_game(database, game_id, timeout=10):
    """Wait until the lobby has recorded the game as a matchmaker game."""
    async def poll():
        while True:
            async with database.acquire() as conn:
                result = await conn.execute(select(
                    matchmaker_queue.c.technical_name,
                ).select_from(
                    matchmaker_queue_game.join(matchmaker_queue)
                ).where(matchmaker_queue_game.c.game_stats_id == game_id))
                row = result.fetchone()
            if row is not None:
                return row.technical_name
            await asyncio.sleep(0.1)

    return await asyncio.wait_for(poll(), timeout)


@fast_forward(70)
async def test_game_launch_request(lobby_server, fake_game_service):
    player1_id, proto1, player2_id, proto2 = await queue_players_for_matchmaking(
        lobby_server
    )

    msg1 = await read_until_command(proto1, "game_launch")
    msg2 = await read_until_command(proto2, "game_launch")

    assert len(fake_game_service.launch_requests) == 1
    request = fake_game_service.launch_requests[0]
    assert "scmp_015" in request["map_name"]
    assert request["host_id"] in (player1_id, player2_id)
    assert sorted(
        request["player_launch_parameters"],
        key=lambda player: player["map_position"],
    ) == [
        {
            "session_id": mock.ANY,
            "player_id": mock.ANY,
            "map_position": 1,
            "team": 2,
            "faction": "uef",
        },
        {
            "session_id": mock.ANY,
            "player_id": mock.ANY,
            "map_position": 2,
            "team": 3,
            "faction": "uef",
        },
    ]
    assert {
        player["player_id"] for player in request["player_launch_parameters"]
    } == {player1_id, player2_id}
    assert request == {
        "request_id": mock.ANY,
        "game_title": "ladder1 Vs ladder2",
        "map_name": request["map_name"],
        "game_type": "matchmaker",
        "game_options": {},
        "leaderboard_id": 2,
        "featured_mod_id": 6,
        "host_id": request["host_id"],
        "player_launch_parameters": mock.ANY,
    }

    # The game service sends the launch to the players
    assert msg1["uid"] == msg2["uid"] == 41956
    assert msg1["mapname"] == msg2["mapname"] == request["map_name"]
    assert msg1["mod"] == "ladder1v1"
    assert msg1["rating_type"] == "ladder_1v1"


@pytest.mark.flaky
@fast_forward(70)
async def test_game_launch_request_map_generator(lobby_server, fake_game_service):
    await queue_players_for_matchmaking(lobby_server, queue_name="neroxis1v1")
    await fake_game_service.wait_for_launch_requests(1)

    assert re.match(
        "neroxis_map_generator_0.0.0_[0-9a-z]{13}_[0-9a-z]{4}",
        fake_game_service.launch_requests[0]["map_name"]
    )


@fast_forward(70)
async def test_game_launch_request_game_options(
    lobby_server,
    tmp_user,
    fake_game_service,
):
    await queue_temp_players_for_matchmaking(
        lobby_server,
        tmp_user,
        num_players=6,
        queue_name="gameoptions"
    )
    await fake_game_service.wait_for_launch_requests(1)

    # The game service only takes string values
    assert fake_game_service.launch_requests[0]["game_options"] == {
        "Share": "ShareUntilDeath",
        "UnitCap": "500"
    }


@fast_forward(30)
async def test_game_matchmaking_launch_success(
    lobby_server,
    database,
    fake_game_service: FakeGameService,
):
    player1_id, proto1, player2_id, proto2 = await queue_players_for_matchmaking(
        lobby_server
    )

    msg = await read_until_command(proto1, "game_launch")
    game_id = msg["uid"]

    assert await wait_for_matchmaker_game(database, game_id) == "ladder1v1"
    # The launch consumed the locks
    assert not fake_game_service.is_locked(player1_id)
    assert not fake_game_service.is_locked(player2_id)

    # The game service refuses to lock players while they are in the game
    await proto1.send_message({
        "command": "game_matchmaking",
        "state": "start",
        "queue_name": "ladder1v1",
    })
    msg = await read_queue_notice(proto1)
    assert msg == {
        "command": "notice",
        "style": "info",
        "text": (
            "Unable to join the ladder1v1 queue: ladder1 can't be matched "
            "while in another game."
        ),
    }
    await read_until_command(
        proto1, "search_info", state="stop", queue_name="ladder1v1", timeout=10
    )

    # Once the game is over they can search again
    fake_game_service.end_game(game_id)
    await start_search(proto1)
    await start_search(proto2)
    await read_until_command(proto1, "match_found", timeout=30)


@fast_forward(15)
async def test_game_matchmaking_start_while_matched(
    lobby_server,
    fake_game_service: FakeGameService,
):
    # Keep the players waiting for the launch
    fake_game_service.launch_outcome = LaunchOutcome.NO_RESULT
    _, proto1, _, _ = await queue_players_for_matchmaking(lobby_server)

    # Trying to queue again after match was found should generate an error
    await proto1.send_message({
        "command": "game_matchmaking",
        "state": "start",
    })

    msg = await read_until_command(proto1, "notice", style="error", timeout=5)
    assert msg["text"].startswith("Can't join a queue while ladder1 is in")


@fast_forward(60)
async def test_game_matchmaking_launch_failure(
    lobby_server,
    fake_game_service: FakeGameService,
):
    fake_game_service.launch_outcome = LaunchOutcome.FAILURE
    fake_game_service.failed_player_ids = {
        await fake_game_service.player_id("ladder1")
    }
    _, proto1, _, proto2 = await queue_players_for_matchmaking(lobby_server)

    msg1 = await read_until_command(proto1, "game_launch")
    await read_until_command(proto2, "game_launch")

    # Both players are told the match is off
    for proto in (proto1, proto2):
        msg = await read_until_command(proto, "match_cancelled", timeout=10)
        assert msg == {"command": "match_cancelled", "game_id": msg1["uid"]}

    # And can search again straight away
    fake_game_service.launch_outcome = LaunchOutcome.SUCCESS
    await start_search(proto1)
    await start_search(proto2)
    await read_until_command(proto1, "match_found", timeout=30)
    await read_until_command(proto2, "match_found", timeout=30)


@fast_forward(60)
async def test_game_matchmaking_launch_rejected(
    lobby_server,
    fake_game_service: FakeGameService,
):
    fake_game_service.launch_outcome = LaunchOutcome.REJECT
    _, proto1, _, proto2 = await queue_players_for_matchmaking(lobby_server)

    for proto in (proto1, proto2):
        msg = await read_until_command(proto, "match_cancelled", timeout=10)
        assert msg == {"command": "match_cancelled", "game_id": None}

    with pytest.raises(asyncio.TimeoutError):
        await read_until_command(proto1, "game_launch", timeout=3)

    # The players aren't punished and can search again
    fake_game_service.launch_outcome = LaunchOutcome.SUCCESS
    await start_search(proto1)
    await start_search(proto2)
    await read_until_command(proto1, "match_found", timeout=30)


@fast_forward(15)
async def test_game_matchmaking_cancel(lobby_server, fake_game_service):
    player_id, proto = await queue_player_for_matchmaking(
        ("ladder1", "ladder1"),
        lobby_server,
        queue_name="ladder1v1"
    )
    # The player is locked while they search
    await fake_game_service.wait_for_lock_state(player_id, locked=True)

    await proto.send_message({
        "command": "game_matchmaking",
        "state": "stop",
    })

    # The server should respond with a matchmaking stop message
    msg = await read_until_command(proto, "search_info")

    assert msg == {
        "command": "search_info",
        "queue_name": "ladder1v1",
        "state": "stop",
    }
    # And release the lock
    await fake_game_service.wait_for_lock_state(player_id, locked=False)

    # Extra message even though the player is not in a queue
    await proto.send_message({
        "command": "game_matchmaking",
        "queue_name": "ladder1v1",
        "state": "stop"
    })
    with pytest.raises(asyncio.TimeoutError):
        await read_until_command(proto, "search_info", timeout=5)


@fast_forward(30)
async def test_game_matchmaking_keeps_lock_while_in_other_queue(
    lobby_server,
    fake_game_service,
):
    player_id, proto = await queue_player_for_matchmaking(
        ("ladder1", "ladder1"),
        lobby_server,
        queue_name="ladder1v1"
    )
    await start_search(proto, "tmm2v2")

    await proto.send_message({
        "command": "game_matchmaking",
        "queue_name": "tmm2v2",
        "state": "stop",
    })
    await read_until_command(proto, "search_info", state="stop", queue_name="tmm2v2")
    await asyncio.sleep(1)

    assert fake_game_service.is_locked(player_id)
    assert not [
        request for request in fake_game_service.lock_requests
        if request["action"]["@type"] == "release"
    ]


@fast_forward(120)
async def test_game_matchmaking_renews_lock(
    lobby_server,
    fake_game_service,
):
    player_id, _ = await queue_player_for_matchmaking(
        ("ladder1", "ladder1"),
        lobby_server,
        queue_name="ladder1v1"
    )
    await fake_game_service.wait_for_lock_state(player_id, locked=True)

    # Without renewals the lock would expire after MATCHMAKER_LOCK_EXPIRY
    await asyncio.sleep(config.MATCHMAKER_LOCK_EXPIRY * 1.5)

    assert fake_game_service.is_locked(player_id)
    assert len([
        request for request in fake_game_service.lock_requests
        if request["player_id"] == player_id
    ]) > 2


@fast_forward(50)
async def test_game_matchmaking_disconnect_releases_lock(
    lobby_server,
    fake_game_service,
):
    player_id, proto = await queue_player_for_matchmaking(
        ("ladder1", "ladder1"),
        lobby_server,
        queue_name="ladder1v1"
    )
    await fake_game_service.wait_for_lock_state(player_id, locked=True)

    await proto.close()

    await fake_game_service.wait_for_lock_state(player_id, locked=False)


@fast_forward(15)
async def test_game_matchmaking_while_in_other_game(
    lobby_server,
    fake_game_service,
):
    player_id, _, proto = await connect_and_sign_in(
        ("ladder1", "ladder1"),
        lobby_server
    )
    await read_until_command(proto, "game_info")
    # The player is in a game the game service runs
    fake_game_service.put_in_game(player_id)

    await proto.send_message({
        "command": "game_matchmaking",
        "state": "start",
        "queue_name": "ladder1v1",
    })

    msg = await read_queue_notice(proto)
    assert msg["text"] == (
        "Unable to join the ladder1v1 queue: ladder1 can't be matched while "
        "in another game."
    )
    await read_until_command(
        proto, "search_info", state="stop", queue_name="ladder1v1", timeout=10
    )
    assert not fake_game_service.is_locked(player_id)


@fast_forward(60)
async def test_game_matchmaking_game_service_unavailable(
    lobby_server,
    fake_game_service,
    monkeypatch,
):
    monkeypatch.setattr(config, "GAME_SERVICE_REQUEST_TIMEOUT", 5)
    fake_game_service.responsive = False
    _, _, proto = await connect_and_sign_in(
        ("ladder1", "ladder1"),
        lobby_server
    )
    await read_until_command(proto, "game_info")

    await proto.send_message({
        "command": "game_matchmaking",
        "state": "start",
        "queue_name": "ladder1v1",
    })

    msg = await read_queue_notice(proto, timeout=30)
    assert msg["text"] == (
        "Unable to join the ladder1v1 queue right now. Please try again later."
    )
    await read_until_command(
        proto, "search_info", state="stop", queue_name="ladder1v1", timeout=10
    )


@pytest.mark.flaky
@fast_forward(60)
async def test_anti_map_repetition(lobby_server, database, fake_game_service):
    played_maps: deque[str] = deque(maxlen=config.LADDER_ANTI_REPETITION_LIMIT)

    # Play a bunch of games and make sure we never get the same map in our
    # recent history.
    for _ in range(20):
        _, proto1, _, proto2 = await queue_players_for_matchmaking(lobby_server)
        msg = await read_until_command(proto1, "game_launch")
        mapname = msg["mapname"]
        game_id = msg["uid"]
        assert mapname not in played_maps
        played_maps.append(mapname)

        # The history only counts recorded matchmaker games
        await wait_for_matchmaker_game(database, game_id)
        fake_game_service.end_game(game_id)

        await asyncio.gather(
            proto1.close(),
            proto2.close()
        )


@fast_forward(10)
async def test_matchmaker_info_message(lobby_server, mocker):
    mocker.patch("server.matchmaker.pop_timer.time", return_value=1_562_000_000)
    mocker.patch(
        "server.matchmaker.matchmaker_queue.time.time",
        return_value=1_562_000_000,
    )

    _, _, proto = await connect_and_sign_in(
        ("ladder1", "ladder1"),
        lobby_server
    )
    # Because the mocking hasn"t taken effect on the first message we need to
    # wait for the second message
    msg = await read_until_command(proto, "matchmaker_info")
    msg = await read_until_command(proto, "matchmaker_info")

    assert "queues" in msg
    for queue in msg["queues"]:
        assert "queue_name" in queue
        assert "team_size" in queue
        assert "num_players" in queue

        assert queue["queue_pop_time"] == "2019-07-01T16:53:21+00:00"
        assert queue["queue_pop_time_delta"] == math.ceil(
            config.QUEUE_POP_TIME_MAX / 2
        )
        assert queue["boundary_80s"] == []
        assert queue["boundary_75s"] == []


@fast_forward(10)
async def test_command_matchmaker_info(lobby_server, mocker):
    mocker.patch("server.matchmaker.pop_timer.time", return_value=1_562_000_000)
    mocker.patch(
        "server.matchmaker.matchmaker_queue.time.time",
        return_value=1_562_000_000,
    )

    _, _, proto = await connect_and_sign_in(
        ("ladder1", "ladder1"),
        lobby_server
    )

    await read_until_command(proto, "game_info")
    # Wait for the dirty reporting to happen
    await read_until_command(proto, "matchmaker_info")

    await proto.send_message({"command": "matchmaker_info"})
    msg = await read_until_command(proto, "matchmaker_info")
    assert "queues" in msg
    assert len(msg["queues"]) == 4
    for queue in msg["queues"]:
        assert "queue_name" in queue
        assert "team_size" in queue
        assert "num_players" in queue

        assert queue["queue_pop_time"] == "2019-07-01T16:53:21+00:00"
        assert queue["queue_pop_time_delta"] == math.ceil(
            config.QUEUE_POP_TIME_MAX / 2
        )
        assert queue["boundary_80s"] == []
        assert queue["boundary_75s"] == []


@fast_forward(10)
async def test_matchmaker_info_message_on_cancel(lobby_server):
    _, _, proto = await connect_and_sign_in(
        ("ladder1", "ladder1"),
        lobby_server
    )

    await read_until_command(proto, "game_info")
    await read_until_command(proto, "matchmaker_info")

    await proto.send_message({
        "command": "game_matchmaking",
        "state": "start",
        "faction": "uef"
    })

    async def read_update_msg():
        while True:
            # Update message because a new player joined the queue
            msg = await read_until_command(proto, "matchmaker_info")

            queue_message = next(
                q for q in msg["queues"] if q["queue_name"] == "ladder1v1"
            )
            if not queue_message["boundary_80s"]:
                continue

            assert len(queue_message["boundary_80s"]) == 1

            return

    await asyncio.wait_for(read_update_msg(), 2)

    await proto.send_message({
        "command": "game_matchmaking",
        "state": "stop",
    })

    # Update message because we left the queue
    msg = await read_until_command(proto, "matchmaker_info")

    queue_message = next(q for q in msg["queues"] if q["queue_name"] == "ladder1v1")
    assert len(queue_message["boundary_80s"]) == 0


@fast_forward(10)
async def test_search_info_messages(lobby_server):
    _, _, proto = await connect_and_sign_in(
        ("ladder1", "ladder1"),
        lobby_server
    )
    await read_until_command(proto, "game_info")

    # Start searching
    await proto.send_message({
        "command": "game_matchmaking",
        "state": "start",
        "faction": "uef"
    })
    msg = await read_until_command(proto, "search_info")
    assert msg == {
        "command": "search_info",
        "queue_name": "ladder1v1",
        "state": "start"
    }
    # TODO: Join a second queue here

    # Stop searching
    await proto.send_message({
        "command": "game_matchmaking",
        "state": "stop",
    })
    msg = await read_until_command(proto, "search_info")
    assert msg == {
        "command": "search_info",
        "queue_name": "ladder1v1",
        "state": "stop"
    }

    with pytest.raises(asyncio.TimeoutError):
        await read_until_command(proto, "search_info", timeout=5)
