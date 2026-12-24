import asyncio
import json
from unittest import mock

import pytest
from aio_pika import DeliveryMode

from server.config import config
from server.game_service_client import (
    GameLaunchFailure,
    GameLaunchRejectedError,
    GameLaunchSuccess,
    GameServiceClient,
    GameServiceError,
    PlayerLaunchParameters
)
from tests.utils import exhaust_callbacks, fast_forward


def make_incoming_message(payload) -> mock.Mock:
    """Build a stand-in for aio_pika's IncomingMessage."""
    message = mock.Mock()
    message.body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()

    process_cm = mock.MagicMock()
    process_cm.__aenter__ = mock.AsyncMock(return_value=None)
    process_cm.__aexit__ = mock.AsyncMock(return_value=False)
    message.process = mock.Mock(return_value=process_cm)
    return message


@pytest.fixture
def mq_service():
    queue = mock.Mock()
    queue.cancel = mock.AsyncMock()
    service = mock.Mock()
    service.declare_queue_and_consume = mock.AsyncMock(
        return_value=(queue, "consumer-tag")
    )
    service.publish = mock.AsyncMock()
    return service


@pytest.fixture
async def client(mq_service):
    client = GameServiceClient(mq_service)
    await client.initialize()
    yield client
    await client.shutdown()


def published_request(mq_service) -> dict:
    return mq_service.publish.call_args.args[2]


async def reply(client: GameServiceClient, mq_service, state: dict) -> None:
    await client._on_reply(make_incoming_message({
        "request_id": published_request(mq_service)["request_id"],
        "state": state,
    }))


async def test_initialize_consumes_replies_and_launch_results(client, mq_service):
    calls = mq_service.declare_queue_and_consume.call_args_list
    assert len(calls) == 2

    reply_call, result_call = calls
    # Replies come through the default exchange, so no binding
    assert reply_call.kwargs["routing_keys"] == []
    assert reply_call.kwargs["queue_name"] == client._reply_queue_name
    assert result_call.kwargs["exchange_name"] == config.MQ_EXCHANGE_NAME
    assert result_call.kwargs["routing_keys"] == [
        "game.launch.success",
        "game.launch.failure",
    ]


async def test_shutdown_cancels_consumers(mq_service):
    client = GameServiceClient(mq_service)
    await client.initialize()
    queue, _ = mq_service.declare_queue_and_consume.return_value

    await client.shutdown()

    queue.cancel.assert_has_calls([
        mock.call("consumer-tag"),
        mock.call("consumer-tag"),
    ])


@pytest.mark.parametrize("state, expected", (
    ("accepted", True),
    ("rejected", False),
))
async def test_acquire_player_lock(client, mq_service, state, expected):
    task = asyncio.create_task(
        client.acquire_player_lock(42, "matchmaker", 60)
    )
    await exhaust_callbacks()

    mq_service.publish.assert_called_once_with(
        config.MQ_EXCHANGE_NAME,
        "player.lock.request",
        {
            "request_id": mock.ANY,
            "player_id": 42,
            "game_type": "matchmaker",
            "action": {"@type": "acquire", "seconds_to_expiry": 60},
        },
        delivery_mode=DeliveryMode.NOT_PERSISTENT,
        reply_to=client._reply_queue_name,
    )

    await reply(client, mq_service, {"@type": state})

    assert await task is expected


async def test_release_player_lock(client, mq_service):
    task = asyncio.create_task(client.release_player_lock(42, "matchmaker"))
    await exhaust_callbacks()

    assert published_request(mq_service) == {
        "request_id": mock.ANY,
        "player_id": 42,
        "game_type": "matchmaker",
        "action": {"@type": "release"},
    }

    await reply(client, mq_service, {"@type": "accepted"})
    await task


@fast_forward(20)
async def test_request_times_out(client, mq_service, monkeypatch):
    monkeypatch.setattr(config, "GAME_SERVICE_REQUEST_TIMEOUT", 5)

    with pytest.raises(GameServiceError):
        await client.acquire_player_lock(42, "matchmaker", 60)

    assert client._pending_replies == {}


async def test_reply_for_other_request_is_ignored(client, mq_service):
    task = asyncio.create_task(
        client.acquire_player_lock(42, "matchmaker", 60)
    )
    await exhaust_callbacks()

    await client._on_reply(make_incoming_message({
        "request_id": "someone else's",
        "state": {"@type": "rejected"},
    }))
    await client._on_reply(make_incoming_message(b"not json"))
    await client._on_reply(make_incoming_message([1, 2]))
    await exhaust_callbacks()
    assert not task.done()

    await reply(client, mq_service, {"@type": "accepted"})
    assert await task is True


def launch_game(client: GameServiceClient):
    return asyncio.create_task(client.request_game_launch(
        game_title="Dostya Vs Rhiza",
        map_name="scmp_007",
        game_type="matchmaker",
        game_options={"Share": "ShareUntilDeath"},
        leaderboard_id=2,
        featured_mod_id=6,
        host_id=1,
        players=[
            PlayerLaunchParameters(100, 1, 1, 2, "uef"),
            PlayerLaunchParameters(200, 2, 2, 3, "cybran"),
        ],
    ))


async def test_request_game_launch_accepted(client, mq_service):
    task = launch_game(client)
    await exhaust_callbacks()

    mq_service.publish.assert_called_once_with(
        config.MQ_EXCHANGE_NAME,
        "game.launch.request",
        {
            "request_id": mock.ANY,
            "game_title": "Dostya Vs Rhiza",
            "map_name": "scmp_007",
            "game_type": "matchmaker",
            "game_options": {"Share": "ShareUntilDeath"},
            "leaderboard_id": 2,
            "featured_mod_id": 6,
            "host_id": 1,
            "player_launch_parameters": [
                {
                    "session_id": 100,
                    "player_id": 1,
                    "map_position": 1,
                    "team": 2,
                    "faction": "uef",
                },
                {
                    "session_id": 200,
                    "player_id": 2,
                    "map_position": 2,
                    "team": 3,
                    "faction": "cybran",
                },
            ],
        },
        delivery_mode=DeliveryMode.PERSISTENT,
        reply_to=client._reply_queue_name,
    )

    await reply(client, mq_service, {"@type": "accepted", "game_id": 7})

    assert await task == 7


async def test_request_game_launch_rejected(client, mq_service):
    task = launch_game(client)
    await exhaust_callbacks()

    await reply(client, mq_service, {"@type": "rejected"})

    with pytest.raises(GameLaunchRejectedError):
        await task


async def test_request_game_launch_malformed_response(client, mq_service):
    task = launch_game(client)
    await exhaust_callbacks()

    await reply(client, mq_service, {"@type": "accepted"})

    with pytest.raises(GameServiceError):
        await task


async def test_wait_for_launch_success(client):
    task = asyncio.create_task(client.wait_for_launch_result(7, 10))
    await exhaust_callbacks()

    await client._on_launch_result(make_incoming_message({
        "@type": "success",
        "game_id": 7,
    }))

    assert await task == GameLaunchSuccess(7)
    assert client._launch_results == {}


async def test_wait_for_launch_failure(client):
    task = asyncio.create_task(client.wait_for_launch_result(7, 10))
    await exhaust_callbacks()

    await client._on_launch_result(make_incoming_message({
        "@type": "failure",
        "game_id": 7,
        "failed_player_ids": [1, 2],
    }))

    assert await task == GameLaunchFailure(7, frozenset({1, 2}))


async def test_launch_result_before_launch_response(client, mq_service):
    task = launch_game(client)
    await exhaust_callbacks()

    # The result is published on another queue, so it may be handled first
    await client._on_launch_result(make_incoming_message({
        "@type": "failure",
        "game_id": 7,
        "failed_player_ids": [2],
    }))
    await reply(client, mq_service, {"@type": "accepted", "game_id": 7})
    game_id = await task

    assert await client.wait_for_launch_result(game_id, 10) == (
        GameLaunchFailure(7, frozenset({2}))
    )


async def test_unclaimed_launch_results_are_bounded(client, monkeypatch):
    monkeypatch.setattr(
        "server.game_service_client.MAX_UNCLAIMED_LAUNCH_RESULTS", 2
    )

    for game_id in (1, 2, 3):
        await client._on_launch_result(make_incoming_message({
            "@type": "success",
            "game_id": game_id,
        }))

    assert list(client._unclaimed_launch_results) == [2, 3]


@pytest.mark.parametrize("payload", (
    {"@type": "success"},
    {"@type": "success", "game_id": "seven"},
    {"@type": "exploded", "game_id": 7},
    {"@type": "failure", "game_id": 7, "failed_player_ids": ["x"]},
))
async def test_malformed_launch_result_is_dropped(client, payload):
    await client._on_launch_result(make_incoming_message(payload))

    assert not client._unclaimed_launch_results


@fast_forward(20)
async def test_wait_for_launch_result_times_out(client):
    with pytest.raises(asyncio.TimeoutError):
        await client.wait_for_launch_result(7, 10)

    assert client._launch_results == {}
