import asyncio

import pytest

from tests.utils import fast_forward

from .conftest import connect_and_sign_in, read_until, read_until_command
from .fake_game_service import LaunchOutcome


async def connect_players(lobby_server):
    res = await asyncio.gather(*[
        connect_and_sign_in(
            (f"ladder{i+1}",) * 2,
            lobby_server
        )
        for i in range(4)
    ])
    protos = [proto for _, _, proto in res]
    ids = [id_ for id_, _, _ in res]

    return protos, ids


async def queue_players_for_matchmaking(lobby_server):
    protos, ids = await connect_players(lobby_server)

    await asyncio.gather(*[
        read_until_command(proto, "game_info") for proto in protos
    ])

    await asyncio.gather(*[
        proto.send_message({
            "command": "game_matchmaking",
            "state": "start",
            "faction": "uef",
            "queue_name": "tmm2v2"
        })
        for proto in protos
    ])

    # If the players did not match, this will fail due to a timeout error
    await asyncio.gather(*[
        read_until_command(proto, "match_found", timeout=30) for proto in protos
    ])

    return protos, ids


async def client_response(proto):
    """Read the `game_launch` the game service sends to the client."""
    return await read_until_command(proto, "game_launch", timeout=10)


async def matchmaking_client_response(proto):
    await read_until_command(proto, "match_found", timeout=30)
    return await client_response(proto)


@fast_forward(10)
async def test_info_message(lobby_server):
    _, _, proto = await connect_and_sign_in(
        ("ladder1", "ladder1"), lobby_server
    )

    await read_until_command(proto, "game_info")

    await proto.send_message({
        "command": "game_matchmaking",
        "state": "start",
        "faction": "uef",
        "mod": "tmm2v2"
    })

    def tmm2v2_populated(msg):
        if msg["command"] != "matchmaker_info":
            return False
        return any(
            q["queue_name"] == "tmm2v2" and q["boundary_80s"]
            for q in msg.get("queues", [])
        )

    msg = await read_until(proto, tmm2v2_populated)

    assert msg["queues"]
    for queue in msg["queues"]:
        boundaries = queue["boundary_80s"]
        ratings = queue["search_ratings"]

        if queue["queue_name"] == "tmm2v2":
            assert boundaries == [[300, 700]]
            # Team queues match on the displayed rating
            assert ratings == [0]
        else:
            assert boundaries == []
            assert ratings == []


@fast_forward(10)
async def test_game_matchmaking(lobby_server):
    protos, _ = await queue_players_for_matchmaking(lobby_server)

    msgs = await asyncio.gather(*[client_response(proto) for proto in protos])

    uid = set(msg["uid"] for msg in msgs)
    assert len(uid) == 1
    for msg in msgs:
        assert msg["init_mode"] == 1
        assert "None" not in msg["name"]
        assert msg["mod"] == "faf"
        assert msg["expected_players"] == 4
        assert msg["team"] in (2, 3)
        assert msg["map_position"] in (1, 2, 3, 4)
        assert msg["faction"] == "uef"


@fast_forward(15)
async def test_game_matchmaking_multiqueue(lobby_server):
    protos, _ = await connect_players(lobby_server)

    await asyncio.gather(*[
        read_until_command(proto, "game_info") for proto in protos
    ])

    await protos[0].send_message({
        "command": "game_matchmaking",
        "state": "start",
        "faction": "uef",
        "queue_name": "ladder1v1"
    })
    await read_until_command(protos[0], "search_info", state="start")
    await asyncio.gather(*[
        proto.send_message({
            "command": "game_matchmaking",
            "state": "start",
            "faction": "aeon",
            "queue_name": "tmm2v2"
        })
        for proto in protos
    ])
    msg = await read_until_command(
        protos[0],
        "search_info",
        queue_name="ladder1v1"
    )
    assert msg["state"] == "stop"

    msgs = await asyncio.gather(*[client_response(proto) for proto in protos])

    uid = set(msg["uid"] for msg in msgs)
    assert len(uid) == 1
    for msg in msgs:
        assert msg["init_mode"] == 1
        assert "None" not in msg["name"]
        assert msg["mod"] == "faf"
        assert msg["expected_players"] == 4
        assert msg["team"] in (2, 3)
        assert msg["map_position"] in (1, 2, 3, 4)
        assert msg["faction"] == "aeon"


@fast_forward(10)
async def test_game_matchmaking_with_parties(lobby_server):
    protos, ids = await connect_players(lobby_server)
    id1, id2, id3, id4 = ids
    proto1, proto2, proto3, proto4 = protos

    # Setup parties
    await proto1.send_message({
        "command": "invite_to_party",
        "recipient_id": id2
    })
    await proto3.send_message({
        "command": "invite_to_party",
        "recipient_id": id4
    })
    await read_until_command(proto2, "party_invite")
    await proto2.send_message({
        "command": "accept_party_invite",
        "sender_id": id1
    })
    await read_until_command(proto4, "party_invite")
    await proto4.send_message({
        "command": "accept_party_invite",
        "sender_id": id3
    })
    await read_until_command(proto1, "update_party")
    await read_until_command(proto3, "update_party")

    await proto1.send_message({
        "command": "set_party_factions",
        "factions": ["seraphim"]
    })
    await proto2.send_message({
        "command": "set_party_factions",
        "factions": ["aeon"]
    })
    await proto3.send_message({
        "command": "set_party_factions",
        "factions": ["cybran"]
    })
    await proto4.send_message({
        "command": "set_party_factions",
        "factions": ["seraphim"]
    })
    await read_until_command(proto1, "update_party")
    await read_until_command(proto3, "update_party")

    # Queue both parties
    await proto1.send_message({
        "command": "game_matchmaking",
        "queue_name": "tmm2v2",
        "state": "start",
    })
    # Change faction selection after queueing
    await proto1.send_message({
        "command": "set_party_factions",
        "factions": ["uef"]
    })
    await proto3.send_message({
        "command": "game_matchmaking",
        "queue_name": "tmm2v2",
        "state": "start",
    })

    msgs = await asyncio.gather(*[
        matchmaking_client_response(proto) for proto in protos
    ])

    uid = set(msg["uid"] for msg in msgs)
    assert len(uid) == 1
    for i, msg in enumerate(msgs):
        assert msg["init_mode"] == 1
        assert "None" not in msg["name"]
        assert msg["mod"] == "faf"
        assert msg["expected_players"] == 4
        assert msg["team"] in (2, 3)
        assert msg["map_position"] in (1, 2, 3, 4)
        assert msg["faction"] == ("uef", "aeon", "cybran", "seraphim")[i]


@pytest.mark.flaky
@fast_forward(30)
async def test_newbie_matchmaking_with_parties(lobby_server):
    """
    This tests that newbies get matched even if the resulting
    game would be too unbalanced normally
    """

    # Two completely new tmm players
    id1, _, proto1 = await connect_and_sign_in(
        ("ladder1", "ladder1"), lobby_server
    )
    id2, _, proto2 = await connect_and_sign_in(
        ("ladder2", "ladder2"), lobby_server
    )
    # Two more experienced players
    _, _, proto3 = await connect_and_sign_in(
        ("tmm1", "tmm1"), lobby_server
    )
    _, _, proto4 = await connect_and_sign_in(
        ("tmm2", "tmm2"), lobby_server
    )
    protos = (proto1, proto2, proto3, proto4)

    await asyncio.gather(*[
        read_until_command(proto, "game_info") for proto in protos
    ])

    # Setup new players in a party
    await proto1.send_message({
        "command": "invite_to_party",
        "recipient_id": id2
    })
    await read_until_command(proto2, "party_invite")
    await proto2.send_message({
        "command": "accept_party_invite",
        "sender_id": id1
    })
    await read_until_command(proto1, "update_party")

    # Queue all players
    await proto1.send_message({
        "command": "game_matchmaking",
        "queue_name": "tmm2v2",
        "state": "start",
    })
    # The tmm players are queuing solo
    await proto3.send_message({
        "command": "game_matchmaking",
        "queue_name": "tmm2v2",
        "state": "start",
    })
    await proto4.send_message({
        "command": "game_matchmaking",
        "queue_name": "tmm2v2",
        "state": "start",
    })

    msgs = await asyncio.gather(*[
        matchmaking_client_response(proto) for proto in protos
    ])

    uid = set(msg["uid"] for msg in msgs)
    assert len(uid) == 1
    for msg in msgs:
        assert msg["init_mode"] == 1
        assert "None" not in msg["name"]
        assert msg["mod"] == "faf"
        assert msg["expected_players"] == 4
        assert msg["team"] in (2, 3)
        assert msg["map_position"] in (1, 2, 3, 4)


@fast_forward(120)
async def test_game_matchmaking_multiqueue_launch_failure(
    lobby_server,
    fake_game_service,
):
    fake_game_service.launch_outcome = LaunchOutcome.FAILURE
    protos, _ = await connect_players(lobby_server)

    await asyncio.gather(*[
        read_until_command(proto, "game_info") for proto in protos
    ])

    await protos[0].send_message({
        "command": "game_matchmaking",
        "state": "start",
        "faction": "cybran",
        "queue_name": "ladder1v1"
    })
    await read_until_command(protos[0], "search_info", state="start")
    await asyncio.gather(*[
        proto.send_message({
            "command": "game_matchmaking",
            "state": "start",
            "faction": "seraphim",
            "queue_name": "tmm2v2"
        })
        for proto in protos
    ])
    await read_until_command(protos[1], "search_info", state="start")
    # tmm2v2 matches so ladder1v1 search is cancelled
    msg = await read_until_command(
        protos[0],
        "search_info",
        queue_name="ladder1v1"
    )
    assert msg["state"] == "stop"

    # The game service couldn't get the players into the game
    await asyncio.gather(*[
        read_until_command(proto, "match_cancelled", timeout=30)
        for proto in protos
    ])

    # Every player can queue again
    for proto in protos:
        await proto.send_message({
            "command": "game_matchmaking",
            "state": "start",
            "faction": "uef"
        })
        await read_until_command(
            proto,
            "search_info",
            state="start",
            queue_name="ladder1v1",
            timeout=5
        )


@fast_forward(60)
async def test_game_matchmaking_multiqueue_multimatch(lobby_server):
    """
    Scenario where both queues could possibly generate a match.
    Queues:
        ladder1v1 - 2 players join
        tmm2v2    - 4 players join
    Result:
        Either one of the queues generates a match, but not both.
    """
    protos, _ = await connect_players(lobby_server)

    await asyncio.gather(*[
        read_until_command(proto, "game_info") for proto in protos
    ])

    ladder1v1_tasks = [
        proto.send_message({
            "command": "game_matchmaking",
            "state": "start",
            "faction": "uef",
            "queue_name": "ladder1v1"
        })
        for proto in protos[:2]
    ]
    await asyncio.gather(*[
        proto.send_message({
            "command": "game_matchmaking",
            "state": "start",
            "faction": "aeon",
            "queue_name": "tmm2v2"
        })
        for proto in protos
    ] + ladder1v1_tasks)
    msg1 = await read_until_command(protos[0], "match_found")
    msg2 = await read_until_command(protos[1], "match_found")

    matched_queue = msg1["queue_name"]
    if matched_queue == "ladder1v1":
        with pytest.raises(asyncio.TimeoutError):
            await read_until_command(protos[2], "match_found", timeout=3)
        with pytest.raises(asyncio.TimeoutError):
            await read_until_command(protos[3], "match_found", timeout=3)
        with pytest.raises(asyncio.TimeoutError):
            await read_until_command(protos[2], "search_info", timeout=3)
        with pytest.raises(asyncio.TimeoutError):
            await read_until_command(protos[3], "search_info", timeout=3)
    else:
        await read_until_command(protos[2], "match_found", timeout=3)
        await read_until_command(protos[3], "match_found", timeout=3)

    assert msg1 == msg2

    def other_cancelled(msg):
        return (
            msg["command"] == "search_info"
            and msg["queue_name"] != matched_queue
        )
    msg1 = await read_until(protos[0], other_cancelled, timeout=3)
    msg2 = await read_until(protos[1], other_cancelled, timeout=3)
    assert msg1 == msg2
    assert msg1["state"] == "stop"


@fast_forward(120)
async def test_game_matchmaking_launch_failure(lobby_server, fake_game_service):
    fake_game_service.launch_outcome = LaunchOutcome.FAILURE
    protos, ids = await queue_players_for_matchmaking(lobby_server)

    msgs = await asyncio.gather(*[client_response(proto) for proto in protos])
    game_id = msgs[0]["uid"]

    for proto in protos:
        msg = await read_until_command(proto, "match_cancelled", timeout=30)
        assert msg == {"command": "match_cancelled", "game_id": game_id}

    # Every player can queue again
    for proto in protos:
        await proto.send_message({
            "command": "game_matchmaking",
            "state": "start",
            "faction": "uef"
        })
        await read_until_command(
            proto,
            "search_info",
            state="start",
            queue_name="ladder1v1",
            timeout=5
        )


@fast_forward(30)
async def test_game_matchmaking_launch_request(lobby_server, fake_game_service):
    protos, ids = await queue_players_for_matchmaking(lobby_server)
    await fake_game_service.wait_for_launch_requests(1)

    request = fake_game_service.launch_requests[0]
    players = request["player_launch_parameters"]
    assert request["game_type"] == "matchmaker"
    assert request["host_id"] in ids
    assert sorted(player["player_id"] for player in players) == sorted(ids)
    assert sorted(player["map_position"] for player in players) == [1, 2, 3, 4]
    assert sorted(player["team"] for player in players) == [2, 2, 3, 3]
    # The launch consumed the players' locks
    for player_id in ids:
        assert not fake_game_service.is_locked(player_id)


@fast_forward(60)
async def test_ratings_initialized_based_on_global(lobby_server):
    test_id, _, proto = await connect_and_sign_in(
        ("test", "test_password"), lobby_server
    )

    msg = await read_until_command(proto, "player_info")
    assert msg == {
        "command": "player_info",
        "players": [
            {
                "id": 1,
                "login": "test",
                "clan": "678",
                "country": "",
                "ratings": {
                    "global": {
                        "rating": [2000.0, 125.0],
                        "number_of_games": 5
                    },
                    "ladder_1v1": {
                        "rating": [2000.0, 125.0],
                        "number_of_games": 5
                    }
                },
                "global_rating": [2000.0, 125.0],
                "ladder_rating": [2000.0, 125.0],
                "number_of_games": 5,
            }
        ]
    }

    await proto.send_message({
        "command": "game_matchmaking",
        "state": "start",
        "faction": "uef",
        "mod": "tmm2v2"
    })

    # Need to connect another user to guarantee triggering a message containing
    # the updated player info
    _, _, proto2 = await connect_and_sign_in(
        ("Rhiza", "puff_the_magic_dragon"), lobby_server
    )

    msg = await read_until_command(proto2, "player_info")
    player = list(filter(lambda p: p["id"] == test_id, msg["players"]))[0]
    assert player == {
        "id": 1,
        "login": "test",
        "clan": "678",
        "country": "",
        "ratings": {
            "global": {
                "rating": [2000.0, 125.0],
                "number_of_games": 5
            },
            "ladder_1v1": {
                "rating": [2000.0, 125.0],
                "number_of_games": 5
            },
            "tmm_2v2": {
                "rating": [2000.0, 250.0],
                "number_of_games": 0
            }
        },
        "global_rating": [2000.0, 125.0],
        "ladder_rating": [2000.0, 125.0],
        "number_of_games": 5,
    }


@fast_forward(30)
async def test_party_cleanup_on_abort(lobby_server):
    for _ in range(3):
        _, _, proto = await connect_and_sign_in(
            ("test", "test_password"), lobby_server
        )
        await read_until_command(proto, "game_info")

        await proto.send_message({
            "command": "game_matchmaking",
            "state": "start",
            "mod": "tmm2v2"
        })
        # The queue was successful. This would time out on failure.
        await read_until_command(proto, "search_info", state="start")

        # Trigger an abort
        await proto.send_message({"some": "garbage"})

        # Loop to reconnect
