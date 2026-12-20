"""
Interfaces with RabbitMQ
"""

import asyncio
import json
import logging
from typing import Awaitable, Callable, ClassVar, Iterable, Optional

import aio_pika
from aio_pika import DeliveryMode, ExchangeType
from aio_pika.abc import (
    AbstractChannel,
    AbstractConnection,
    AbstractExchange,
    AbstractIncomingMessage,
    AbstractQueue
)
from aio_pika.exceptions import ProbableAuthenticationError

from .asyncio_extensions import synchronizedmethod
from .config import TRACE, config
from .core import Service
from .decorators import with_logger


class ConnectionAttemptFailed(ConnectionError):
    pass


@with_logger
class MessageQueueService(Service):
    """
    Service handling connection to the message queue
    and providing an interface to publish messages.
    """

    _logger: ClassVar[logging.Logger]

    def __init__(self) -> None:
        self._connection: Optional[AbstractConnection] = None
        self._channel: Optional[AbstractChannel] = None
        # Publishes run in transactions, and acknowledgements sent on a channel
        # in the middle of a transaction break it. So consumers get a channel
        # of their own.
        self._consumer_channel: Optional[AbstractChannel] = None
        self._exchanges: dict[str, AbstractExchange] = {}
        self._exchange_types: dict[str, ExchangeType] = {}
        self._is_ready = False

        config.register_callback("MQ_USER", self.reconnect)
        config.register_callback("MQ_PASSWORD", self.reconnect)
        config.register_callback("MQ_VHOST", self.reconnect)
        config.register_callback("MQ_SERVER", self.reconnect)
        config.register_callback("MQ_PORT", self.reconnect)

    @synchronizedmethod("initialization_lock")
    async def initialize(self) -> None:
        if self._is_ready:
            return

        try:
            await self._connect()
        except ConnectionAttemptFailed:
            return
        self._is_ready = True

        await self._declare_exchange(config.MQ_EXCHANGE_NAME, ExchangeType.TOPIC)

    async def _connect(self) -> None:
        try:
            self._connection = await aio_pika.connect_robust(
                "amqp://{user}:{password}@{server}:{port}/{vhost}".format(
                    user=config.MQ_USER,
                    password=config.MQ_PASSWORD,
                    vhost=config.MQ_VHOST,
                    server=config.MQ_SERVER,
                    port=config.MQ_PORT,
                ),
                loop=asyncio.get_running_loop(),
            )
        except ProbableAuthenticationError as e:
            self._logger.warning(
                "Unable to connect to RabbitMQ. Incorrect credentials?", exc_info=True
            )
            raise ConnectionAttemptFailed from e
        except ConnectionError as e:
            self._logger.warning(
                "Unable to connect to RabbitMQ. Is it running?", exc_info=True
            )
            raise ConnectionAttemptFailed from e
        except Exception as e:
            self._logger.warning(
                "Unable to connect to RabbitMQ due to unhandled excpetion %s. Incorrect vhost?",
                e,
                exc_info=True,
            )
            raise ConnectionAttemptFailed from e

        assert self._connection is not None

        self._channel = await self._connection.channel(publisher_confirms=False)
        self._consumer_channel = await self._connection.channel(
            publisher_confirms=False
        )
        self._logger.debug("Connected to RabbitMQ %r", self._connection)

    async def declare_exchange(
        self, exchange_name: str, exchange_type: ExchangeType = ExchangeType.TOPIC, durable: bool = True
    ) -> None:
        await self.initialize()
        if not self._is_ready:
            self._logger.warning(
                "Not connected to RabbitMQ, unable to declare exchange."
            )
            return

        await self._declare_exchange(exchange_name, exchange_type, durable)

    async def _declare_exchange(
        self, exchange_name: str, exchange_type: ExchangeType, durable: bool = True
    ) -> None:
        assert self._channel is not None

        new_exchange = await self._channel.declare_exchange(
            exchange_name,
            exchange_type,
            durable=durable,
        )

        self._exchanges[exchange_name] = new_exchange
        self._exchange_types[exchange_name] = exchange_type

    @synchronizedmethod("initialization_lock")
    async def shutdown(self) -> None:
        self._is_ready = False
        await self._shutdown()

    async def _shutdown(self) -> None:
        if self._consumer_channel is not None:
            await self._consumer_channel.close()
            self._consumer_channel = None

        if self._channel is not None:
            await self._channel.close()
            self._channel = None

        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    async def publish(
        self,
        exchange_name: str,
        routing: str,
        payload: dict,
        mandatory: bool = False,
        delivery_mode: DeliveryMode = DeliveryMode.PERSISTENT,
        reply_to: Optional[str] = None,
    ) -> None:
        await self.publish_many(
            exchange_name,
            routing,
            [payload],
            mandatory=mandatory,
            delivery_mode=delivery_mode,
            reply_to=reply_to,
        )

    # The channel runs one transaction at a time. Concurrent transactions
    # interleave their commands and the broker closes the channel.
    @synchronizedmethod("publish_lock")
    async def publish_many(
        self,
        exchange_name: str,
        routing: str,
        payloads: Iterable[dict],
        mandatory: bool = False,
        delivery_mode: DeliveryMode = DeliveryMode.PERSISTENT,
        reply_to: Optional[str] = None,
    ) -> None:
        if not self._is_ready:
            self._logger.warning(
                "Not connected to RabbitMQ, unable to publish message."
            )
            return

        assert self._channel is not None

        exchange = self._exchanges.get(exchange_name)
        if exchange is None:
            raise KeyError(f"Unknown exchange {exchange_name}.")

        async with self._channel.transaction():
            for payload in payloads:
                message = aio_pika.Message(
                    json.dumps(payload).encode(),
                    delivery_mode=delivery_mode,
                    content_type="application/json",
                    reply_to=reply_to
                )
                await exchange.publish(
                    message,
                    routing_key=routing,
                    mandatory=mandatory
                )
                self._logger.log(
                    TRACE,
                    "Published message %s to %s/%s",
                    payload,
                    exchange_name,
                    routing
                )

    async def declare_queue_and_consume(
        self,
        exchange_name: str,
        routing_keys: list[str],
        callback: Callable[[AbstractIncomingMessage], Awaitable[None]],
        queue_name: str = "",
        exclusive: bool = True,
        auto_delete: bool = True,
        durable: bool = False,
    ) -> Optional[tuple[AbstractQueue, str]]:
        """
        Declare a queue, bind it to an exchange with the given routing key, and
        start consuming. Returns `(queue, consumer_tag)` so the caller can
        cancel on shutdown. Returns None if the broker connection is not ready.
        """
        await self.initialize()
        if not self._is_ready:
            self._logger.warning(
                "Not connected to RabbitMQ, unable to declare consumer queue."
            )
            return None

        assert self._consumer_channel is not None

        exchange = self._exchanges.get(exchange_name)
        if exchange is None:
            raise KeyError(f"Unknown exchange {exchange_name}.")

        queue = await self._consumer_channel.declare_queue(
            queue_name,
            exclusive=exclusive,
            auto_delete=auto_delete,
            durable=durable,
        )
        for routing_key in routing_keys:
            await queue.bind(exchange, routing_key=routing_key)
        consumer_tag = await queue.consume(callback)

        self._logger.debug(
            "Consuming from queue %r bound to %s/%s",
            queue.name, exchange_name, routing_keys,
        )
        return queue, consumer_tag

    @synchronizedmethod("initialization_lock")
    async def reconnect(self) -> None:
        self._is_ready = False
        await self._shutdown()

        try:
            await self._connect()
        except ConnectionAttemptFailed:
            return

        for exchange_name in list(self._exchanges.keys()):
            await self._declare_exchange(
                exchange_name, self._exchange_types[exchange_name]
            )
        self._is_ready = True
