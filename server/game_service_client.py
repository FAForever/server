"""
Client for the faf-game-service, which owns service controlled games.

# Wire contract
All messages are JSON objects in snake_case on the `MQ_EXCHANGE_NAME` topic
exchange.

- `player.lock.request`: lock a player for a service controlled game type, or
  release that lock. While a player holds a lock they can't host, join or be
  launched into any other game. Acquiring a lock the player already holds for
  the same game type extends it. The game service replies with a
  `PlayerLockResponse` to the queue named in the `reply_to` property.
- `game.launch.request`: launch a game for a set of players. Every player must
  be free or hold a lock for the request's game type, and the request consumes
  those locks whatever its outcome. The game service replies with a
  `ServiceGameResponse` to the `reply_to` queue.
- `game.launch.success` / `game.launch.failure`: published by the game service
  for every game it launches (or fails to launch), including the ones other
  services or players started.
"""

import asyncio
import json
import logging
import socket
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, ClassVar, Iterable, Optional, Union

from aio_pika import DeliveryMode
from aio_pika.abc import AbstractIncomingMessage, AbstractQueue

from .config import config
from .core import Service
from .decorators import with_logger
from .message_queue_service import MessageQueueService

PLAYER_LOCK_REQUEST_ROUTING_KEY = "player.lock.request"
GAME_LAUNCH_REQUEST_ROUTING_KEY = "game.launch.request"
GAME_LAUNCH_SUCCESS_ROUTING_KEY = "game.launch.success"
GAME_LAUNCH_FAILURE_ROUTING_KEY = "game.launch.failure"

# Launch results for games nobody is waiting for yet. Every lobby instance
# receives the results of every game, so this only has to hold the few that
# arrive before the launch response for that game has been handled.
MAX_UNCLAIMED_LAUNCH_RESULTS = 256


class GameServiceError(Exception):
    """The game service could not be reached or did not answer in time."""


class GameLaunchRejectedError(Exception):
    """The game service refused to launch the requested game."""


@dataclass(frozen=True)
class PlayerLaunchParameters:
    session_id: int
    player_id: int
    map_position: int
    team: int
    faction: str


@dataclass(frozen=True)
class GameLaunchSuccess:
    game_id: int


@dataclass(frozen=True)
class GameLaunchFailure:
    game_id: int
    # The players who didn't reach the lobby in time or closed their game
    failed_player_ids: frozenset[int]


GameLaunchResult = Union[GameLaunchSuccess, GameLaunchFailure]


@with_logger
class GameServiceClient(Service):
    """
    Sends player lock and game launch requests to the faf-game-service and
    tracks the results of the games it launches.
    """

    _logger: ClassVar[logging.Logger]

    def __init__(self, message_queue_service: MessageQueueService):
        self.message_queue_service = message_queue_service

        self._reply_queue_name = (
            f"{config.MQ_EXCHANGE_NAME}.lobby.game_service.reply"
            f".{socket.gethostname()}"
        )
        self._launch_result_queue_name = (
            f"{config.MQ_EXCHANGE_NAME}.lobby.game.launch.result"
            f".{socket.gethostname()}"
        )
        self._consumers: list[tuple[AbstractQueue, str]] = []
        self._pending_replies: dict[str, asyncio.Future] = {}
        self._launch_results: dict[int, asyncio.Future] = {}
        self._unclaimed_launch_results: OrderedDict[int, GameLaunchResult] = OrderedDict()

    async def initialize(self) -> None:
        # Replies are sent through the default exchange, which routes by queue
        # name, so the reply queue needs no binding.
        reply_consumer = await self.message_queue_service.declare_queue_and_consume(
            exchange_name=config.MQ_EXCHANGE_NAME,
            routing_keys=[],
            callback=self._on_reply,
            queue_name=self._reply_queue_name,
        )
        if reply_consumer is not None:
            self._consumers.append(reply_consumer)

        launch_result_consumer = await self.message_queue_service.declare_queue_and_consume(
            exchange_name=config.MQ_EXCHANGE_NAME,
            routing_keys=[
                GAME_LAUNCH_SUCCESS_ROUTING_KEY,
                GAME_LAUNCH_FAILURE_ROUTING_KEY,
            ],
            callback=self._on_launch_result,
            queue_name=self._launch_result_queue_name,
        )
        if launch_result_consumer is not None:
            self._consumers.append(launch_result_consumer)

    async def shutdown(self) -> None:
        for queue, consumer_tag in self._consumers:
            try:
                await queue.cancel(consumer_tag)
            except Exception:
                self._logger.debug("Unable to cancel consumer", exc_info=True)
        self._consumers.clear()

        for future in (
            *self._pending_replies.values(),
            *self._launch_results.values(),
        ):
            if not future.done():
                future.set_exception(GameServiceError("Shutting down"))
        self._pending_replies.clear()
        self._launch_results.clear()

    async def acquire_player_lock(
        self,
        player_id: int,
        game_type: str,
        seconds_to_expiry: int,
    ) -> bool:
        """
        Lock the player for `game_type`, or extend the lock they already hold
        for it.

        # Returns
        Whether the game service granted the lock. It is refused while the
        player is in a game or holds a lock for another game type.

        # Errors
        Raises `GameServiceError` if the game service didn't answer in time.
        """
        response = await self._request(
            PLAYER_LOCK_REQUEST_ROUTING_KEY,
            {
                "player_id": player_id,
                "game_type": game_type,
                "action": {
                    "@type": "acquire",
                    "seconds_to_expiry": seconds_to_expiry,
                },
            },
        )
        return _state_type(response) == "accepted"

    async def release_player_lock(self, player_id: int, game_type: str) -> None:
        """
        Release the lock the player holds for `game_type`, if any.

        # Errors
        Raises `GameServiceError` if the game service didn't answer in time.
        """
        await self._request(
            PLAYER_LOCK_REQUEST_ROUTING_KEY,
            {
                "player_id": player_id,
                "game_type": game_type,
                "action": {"@type": "release"},
            },
        )

    async def request_game_launch(
        self,
        game_title: str,
        map_name: str,
        game_type: str,
        game_options: dict[str, str],
        leaderboard_id: int,
        featured_mod_id: int,
        host_id: int,
        players: Iterable[PlayerLaunchParameters],
    ) -> int:
        """
        Ask the game service to launch a game. The request consumes the locks
        the players hold for `game_type`, even if it is rejected.

        Once accepted, wait for the outcome with `wait_for_launch_result`.

        # Returns
        The id of the launched game.

        # Errors
        Raises `GameLaunchRejectedError` if the game service rejected the
        launch, or `GameServiceError` if it didn't answer in time.
        """
        response = await self._request(
            GAME_LAUNCH_REQUEST_ROUTING_KEY,
            {
                "game_title": game_title,
                "map_name": map_name,
                "game_type": game_type,
                "game_options": game_options,
                "leaderboard_id": leaderboard_id,
                "featured_mod_id": featured_mod_id,
                "host_id": host_id,
                "player_launch_parameters": [
                    {
                        "session_id": player.session_id,
                        "player_id": player.player_id,
                        "map_position": player.map_position,
                        "team": player.team,
                        "faction": player.faction,
                    }
                    for player in players
                ],
            },
            delivery_mode=DeliveryMode.PERSISTENT,
        )
        if _state_type(response) != "accepted":
            raise GameLaunchRejectedError()

        try:
            game_id = int(response["state"]["game_id"])
        except (KeyError, TypeError, ValueError) as e:
            raise GameServiceError(
                f"Malformed game launch response {response}"
            ) from e

        self._expect_launch_result(game_id)
        return game_id

    async def wait_for_launch_result(
        self,
        game_id: int,
        timeout: float,
    ) -> GameLaunchResult:
        """
        Wait until the game service reports whether the game it accepted
        launched.

        # Errors
        Raises `asyncio.TimeoutError` if no result arrived within `timeout`.
        """
        future = self._expect_launch_result(game_id)
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout)
        finally:
            self._launch_results.pop(game_id, None)

    def _expect_launch_result(self, game_id: int) -> asyncio.Future:
        future = self._launch_results.get(game_id)
        if future is None:
            future = asyncio.get_running_loop().create_future()
            self._launch_results[game_id] = future
            result = self._unclaimed_launch_results.pop(game_id, None)
            if result is not None:
                future.set_result(result)
        return future

    async def _request(
        self,
        routing_key: str,
        payload: dict[str, Any],
        delivery_mode: DeliveryMode = DeliveryMode.NOT_PERSISTENT,
    ) -> dict[str, Any]:
        request_id = str(uuid.uuid4())
        future = asyncio.get_running_loop().create_future()
        self._pending_replies[request_id] = future
        try:
            await self.message_queue_service.publish(
                config.MQ_EXCHANGE_NAME,
                routing_key,
                {"request_id": request_id, **payload},
                delivery_mode=delivery_mode,
                reply_to=self._reply_queue_name,
            )
            return await asyncio.wait_for(
                future,
                float(config.GAME_SERVICE_REQUEST_TIMEOUT),
            )
        except asyncio.TimeoutError as e:
            raise GameServiceError(
                f"No reply from the game service to {routing_key} "
                f"request {request_id}"
            ) from e
        finally:
            self._pending_replies.pop(request_id, None)

    async def _on_reply(self, message: AbstractIncomingMessage) -> None:
        async with message.process(requeue=False):
            payload = self._parse(message, "game service reply")
            if payload is None:
                return

            request_id = payload.get("request_id")
            future = (
                self._pending_replies.get(request_id)
                if isinstance(request_id, str)
                else None
            )
            if future is None:
                self._logger.debug(
                    "Dropping game service reply nobody is waiting for: %s",
                    payload,
                )
                return

            if not future.done():
                future.set_result(payload)

    async def _on_launch_result(self, message: AbstractIncomingMessage) -> None:
        async with message.process(requeue=False):
            payload = self._parse(message, "game launch result")
            if payload is None:
                return

            try:
                game_id = int(payload["game_id"])
                result_type = payload.get("@type")
                if result_type == "success":
                    result: GameLaunchResult = GameLaunchSuccess(game_id)
                elif result_type == "failure":
                    result = GameLaunchFailure(
                        game_id,
                        frozenset(
                            int(player_id)
                            for player_id in payload.get("failed_player_ids", ())
                        ),
                    )
                else:
                    self._logger.warning(
                        "Dropping game launch result of unknown type: %s",
                        payload,
                    )
                    return
            except (KeyError, TypeError, ValueError):
                self._logger.warning(
                    "Dropping malformed game launch result: %s", payload
                )
                return

            future = self._launch_results.get(game_id)
            if future is not None:
                if not future.done():
                    future.set_result(result)
                return

            self._unclaimed_launch_results[game_id] = result
            while len(self._unclaimed_launch_results) > MAX_UNCLAIMED_LAUNCH_RESULTS:
                self._unclaimed_launch_results.popitem(last=False)

    def _parse(
        self,
        message: AbstractIncomingMessage,
        description: str,
    ) -> Optional[dict[str, Any]]:
        try:
            payload = json.loads(message.body)
        except (ValueError, UnicodeDecodeError):
            self._logger.warning("Dropping %s with non-JSON body", description)
            return None

        if not isinstance(payload, dict):
            self._logger.warning(
                "Dropping %s: payload is not a JSON object", description
            )
            return None

        return payload


def _state_type(response: dict[str, Any]) -> Optional[str]:
    state = response.get("state")
    if not isinstance(state, dict):
        return None
    return state.get("@type")
