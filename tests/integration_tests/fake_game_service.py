"""
A stand in for the faf-game-service that speaks its RabbitMQ contract, so the
integration tests can exercise the lobby's `GameServiceClient` for real.

It keeps the player lock rules of the real service, sends `game_launch` to the
players' clients, writes the `game_stats` row and publishes the launch result.
Tests choose how launches end through `launch_outcome`.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import json
import logging
from dataclasses import dataclass
from typing import Any, Callable, Optional

import aio_pika
from aio_pika import DeliveryMode, ExchangeType
from aio_pika.abc import (
    AbstractChannel,
    AbstractConnection,
    AbstractExchange,
    AbstractIncomingMessage,
    AbstractQueue
)
from sqlalchemy import func, select

from server.config import config
from server.db.models import (
    game_featuredMods,
    game_player_stats,
    game_stats,
    leaderboard,
    login,
    map_version
)
from server.game_service_client import (
    GAME_LAUNCH_FAILURE_ROUTING_KEY,
    GAME_LAUNCH_REQUEST_ROUTING_KEY,
    GAME_LAUNCH_SUCCESS_ROUTING_KEY,
    PLAYER_LOCK_REQUEST_ROUTING_KEY
)

logger = logging.getLogger(__name__)

FACTION_INDEXES = {"uef": 1, "aeon": 2, "cybran": 3, "seraphim": 4}


class LaunchOutcome(enum.Enum):
    # Every player reaches the lobby and the game starts
    SUCCESS = "success"
    # The players in `FakeGameService.failed_player_ids` (by default, all of
    # them) don't reach the lobby in time
    FAILURE = "failure"
    # The game service refuses the launch request
    REJECT = "reject"
    # The launch is accepted but its result is never published
    NO_RESULT = "no_result"


@dataclass
class PlayerLock:
    game_type: str
    expires_at: float


class FakeGameService:
    def __init__(
        self,
        database,
        allocate_game_id: Callable[[], int],
    ):
        self.database = database
        self._allocate_game_id = allocate_game_id

        self.launch_outcome = LaunchOutcome.SUCCESS
        self.failed_player_ids: Optional[set[int]] = None
        # Whether lock requests are answered at all
        self.responsive = True

        # Every request received, in order
        self.lock_requests: list[dict[str, Any]] = []
        self.launch_requests: list[dict[str, Any]] = []

        self._locks: dict[int, PlayerLock] = {}
        # Players currently in a game, by game id
        self._in_game: dict[int, int] = {}

        self._connection: Optional[AbstractConnection] = None
        self._channel: Optional[AbstractChannel] = None
        self._exchange: Optional[AbstractExchange] = None
        self._client_exchange: Optional[AbstractExchange] = None
        self._queue: Optional[AbstractQueue] = None
        self._consumer_tag: Optional[str] = None
        self._requests_changed = asyncio.Condition()

    async def start(self) -> None:
        self._connection = await aio_pika.connect(
            f"amqp://{config.MQ_USER}:{config.MQ_PASSWORD}"
            f"@{config.MQ_SERVER}:{config.MQ_PORT}/{config.MQ_VHOST}"
        )
        self._channel = await self._connection.channel()
        self._exchange = await self._channel.declare_exchange(
            config.MQ_EXCHANGE_NAME, ExchangeType.TOPIC, durable=True
        )
        self._client_exchange = await self._channel.declare_exchange(
            config.CLIENT_EXCHANGE_NAME, ExchangeType.TOPIC, durable=True
        )
        self._queue = await self._channel.declare_queue("", exclusive=True)
        for routing_key in (
            PLAYER_LOCK_REQUEST_ROUTING_KEY,
            GAME_LAUNCH_REQUEST_ROUTING_KEY,
        ):
            await self._queue.bind(self._exchange, routing_key=routing_key)
        self._consumer_tag = await self._queue.consume(self._on_request)

    async def stop(self) -> None:
        if self._queue is not None and self._consumer_tag is not None:
            with contextlib.suppress(Exception):
                await self._queue.cancel(self._consumer_tag)
        if self._connection is not None:
            await self._connection.close()

    # Test helpers

    def is_locked(self, player_id: int, game_type: str = "matchmaker") -> bool:
        lock = self._locks.get(player_id)
        return (
            lock is not None
            and lock.game_type == game_type
            and lock.expires_at > _now()
        )

    async def player_id(self, login_name: str) -> int:
        async with self.database.acquire() as conn:
            return await conn.scalar(
                select(login.c.id).where(login.c.login == login_name)
            )

    def is_in_game(self, player_id: int) -> bool:
        return player_id in self._in_game

    def put_in_game(self, player_id: int, game_id: int = 0) -> None:
        """Pretend the player is in a game the lobby doesn't know about."""
        self._in_game[player_id] = game_id

    def end_game(self, game_id: int) -> None:
        """The game ended and its players are free again."""
        for player_id, player_game_id in list(self._in_game.items()):
            if player_game_id == game_id:
                del self._in_game[player_id]

    async def wait_for_lock_state(
        self,
        player_id: int,
        locked: bool,
        timeout: float = 10,
    ) -> None:
        async with self._requests_changed:
            await asyncio.wait_for(
                self._requests_changed.wait_for(
                    lambda: self.is_locked(player_id) is locked
                ),
                timeout,
            )

    async def wait_for_launch_requests(self, count: int, timeout: float = 30) -> None:
        async with self._requests_changed:
            await asyncio.wait_for(
                self._requests_changed.wait_for(
                    lambda: len(self.launch_requests) >= count
                ),
                timeout,
            )

    # Message handling

    async def _on_request(self, message: AbstractIncomingMessage) -> None:
        async with message.process(requeue=False):
            try:
                payload = json.loads(message.body)
            except ValueError:
                logger.warning("Fake game service got a non-JSON request")
                return

            if message.routing_key == PLAYER_LOCK_REQUEST_ROUTING_KEY:
                if not self.responsive:
                    return
                self.lock_requests.append(payload)
                state = self._handle_lock(payload)
                await self._reply(message, payload, {"@type": state})
            elif message.routing_key == GAME_LAUNCH_REQUEST_ROUTING_KEY:
                self.launch_requests.append(payload)
                await self._handle_launch(message, payload)

            async with self._requests_changed:
                self._requests_changed.notify_all()

    def _handle_lock(self, payload: dict[str, Any]) -> str:
        player_id = payload["player_id"]
        game_type = payload["game_type"]
        action = payload["action"]
        lock = self._locks.get(player_id)
        if lock is not None and lock.expires_at <= _now():
            del self._locks[player_id]
            lock = None

        if action["@type"] == "acquire":
            if self.is_in_game(player_id):
                return "rejected"
            if lock is not None and lock.game_type != game_type:
                return "rejected"
            self._locks[player_id] = PlayerLock(
                game_type,
                _now() + action["seconds_to_expiry"],
            )
            return "accepted"

        if action["@type"] == "release":
            if lock is not None and lock.game_type == game_type:
                del self._locks[player_id]
            return "accepted"

        return "rejected"

    async def _handle_launch(
        self,
        message: AbstractIncomingMessage,
        payload: dict[str, Any],
    ) -> None:
        players = payload["player_launch_parameters"]
        player_ids = [player["player_id"] for player in players]
        game_type = payload["game_type"]

        can_launch = all(
            not self.is_in_game(player_id)
            and (
                player_id not in self._locks
                or self.is_locked(player_id, game_type)
            )
            for player_id in player_ids
        )
        # The request consumes the locks whatever its outcome
        for player_id in player_ids:
            if self.is_locked(player_id, game_type):
                del self._locks[player_id]

        if not can_launch or self.launch_outcome is LaunchOutcome.REJECT:
            await self._reply(message, payload, {"@type": "rejected"})
            return

        game_id = self._allocate_game_id()
        for player_id in player_ids:
            self._in_game[player_id] = game_id

        await self._reply(
            message,
            payload,
            {"@type": "accepted", "game_id": game_id},
        )
        await self._send_game_launch(game_id, payload)

        if self.launch_outcome is LaunchOutcome.SUCCESS:
            await self._insert_game_stats(game_id, payload)
            await self._publish(
                GAME_LAUNCH_SUCCESS_ROUTING_KEY,
                {"@type": "success", "game_id": game_id},
            )
        elif self.launch_outcome is LaunchOutcome.FAILURE:
            failed = (
                player_ids
                if self.failed_player_ids is None
                else [p for p in player_ids if p in self.failed_player_ids]
            )
            self.end_game(game_id)
            await self._publish(
                GAME_LAUNCH_FAILURE_ROUTING_KEY,
                {
                    "@type": "failure",
                    "game_id": game_id,
                    "failed_player_ids": failed,
                },
            )

    async def _send_game_launch(
        self,
        game_id: int,
        payload: dict[str, Any],
    ) -> None:
        async with self.database.acquire() as conn:
            mod = await conn.scalar(
                select(game_featuredMods.c.gamemod)
                .where(game_featuredMods.c.id == payload["featured_mod_id"])
            )
            rating_type = await conn.scalar(
                select(leaderboard.c.technical_name)
                .where(leaderboard.c.id == payload["leaderboard_id"])
            )

        players = payload["player_launch_parameters"]
        for player in players:
            await self._client_exchange.publish(
                _message({
                    "target": {
                        "@type": "session",
                        "session_id": player["session_id"],
                    },
                    "message": {
                        "command": "game_launch",
                        "args": [],
                        "uid": game_id,
                        "name": payload["game_title"],
                        "mod": mod,
                        "init_mode": 1,
                        "game_type": payload["game_type"],
                        "rating_type": rating_type,
                        "mapname": payload["map_name"],
                        "map_position": player["map_position"],
                        "expected_players": len(players),
                        "game_options": payload["game_options"],
                        "team": player["team"],
                        "faction": player["faction"],
                    },
                }),
                routing_key="outbound",
            )

    async def _insert_game_stats(
        self,
        game_id: int,
        payload: dict[str, Any],
    ) -> None:
        async with self.database.acquire() as conn:
            map_id = await conn.scalar(
                select(map_version.c.id)
                .where(map_version.c.folder_name == payload["map_name"])
            )
            await conn.execute(game_stats.insert().values(
                id=game_id,
                startTime=func.now(),
                gameType="DEMORALIZATION",
                gameMod=payload["featured_mod_id"],
                host=payload["host_id"],
                mapId=map_id,
                gameName=payload["game_title"],
                validity=0,
            ))
            await conn.execute(game_player_stats.insert(), [
                {
                    "gameId": game_id,
                    "playerId": player["player_id"],
                    "AI": False,
                    "faction": FACTION_INDEXES.get(player["faction"], 0),
                    "color": player["map_position"],
                    "team": player["team"],
                    "place": player["map_position"],
                    "mean": 0,
                    "deviation": 0,
                    "score": 0,
                }
                for player in payload["player_launch_parameters"]
            ])

    async def _reply(
        self,
        message: AbstractIncomingMessage,
        payload: dict[str, Any],
        state: dict[str, Any],
    ) -> None:
        await self._channel.default_exchange.publish(
            _message({"request_id": payload["request_id"], "state": state}),
            routing_key=message.reply_to,
        )

    async def _publish(self, routing_key: str, payload: dict[str, Any]) -> None:
        await self._exchange.publish(
            _message(payload, DeliveryMode.PERSISTENT),
            routing_key=routing_key,
        )


def _now() -> float:
    # The loop's clock, so that `fast_forward` also ages the locks
    return asyncio.get_running_loop().time()


def _message(
    payload: dict[str, Any],
    delivery_mode: DeliveryMode = DeliveryMode.NOT_PERSISTENT,
) -> aio_pika.Message:
    return aio_pika.Message(
        json.dumps(payload).encode(),
        content_type="application/json",
        delivery_mode=delivery_mode,
    )
