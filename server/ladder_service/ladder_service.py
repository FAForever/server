"""
Manages interactions between players and matchmakers
"""
import asyncio
import contextlib
import json
import logging
import random
import statistics
import weakref
from collections import defaultdict
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Coroutine,
    NamedTuple,
    Optional,
    cast
)

import aiocron
import humanize
from sqlalchemy import and_, func, select, text, true

from server import metrics
from server.config import MAP_POOL_RATING_SELECTION_FUNCTIONS, config
from server.core import Service
from server.db import FAFDatabase
from server.db.models import (
    game_featuredMods,
    game_player_stats,
    game_stats,
    leaderboard,
    leaderboard_rating_journal,
    map_pool,
    map_pool_map_version,
    map_version,
    matchmaker_queue,
    matchmaker_queue_game,
    matchmaker_queue_map_pool
)
from server.decorators import with_logger
from server.exceptions import DisabledError
from server.game_service import GameService
from server.game_service_client import (
    GameLaunchFailure,
    GameLaunchRejectedError,
    GameServiceClient,
    GameServiceError,
    PlayerLaunchParameters
)
from server.ladder_service.game_name import game_name
from server.ladder_service.veto_system import VetoService
from server.ladder_service.violation_service import ViolationService
from server.matchmaker import (
    MapPool,
    MatchmakerQueue,
    MatchmakerQueueMapPool,
    OnMatchedCallback,
    Search
)
from server.metrics import MatchLaunch
from server.players import Player, PlayerState
from server.timing import LazyIntervalTimer
from server.types import Map, MapPoolMap, NeroxisGeneratedMap

if TYPE_CHECKING:
    from server.lobbyconnection import LobbyConnection


@with_logger
class LadderService(Service):
    """
    Service responsible for managing the automatches. Does matchmaking, updates
    statistics, and launches the games.
    """

    _logger: ClassVar[logging.Logger]

    def __init__(
        self,
        database: FAFDatabase,
        game_service: GameService,
        violation_service: ViolationService,
        veto_service: VetoService,
        game_service_client: GameServiceClient,
    ):
        self._db = database
        self._informed_players: set[Player] = set()
        self.game_service = game_service
        self.queues: dict[str, MatchmakerQueue] = {}
        self.violation_service = violation_service
        self.veto_service = veto_service
        self.game_service_client = game_service_client

        self._searches: dict[Player, dict[str, Search]] = defaultdict(dict)
        self._allow_new_searches = True
        # Serializes the game service lock and launch requests of each player,
        # so that a release or renewal can't overtake an acquire or a launch.
        self._player_request_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._lock_renewal_timer: Optional[LazyIntervalTimer] = None

    async def initialize(self) -> None:
        await self.update_data()
        self._update_cron = aiocron.crontab("*/10 * * * *", func=self.update_data)
        self._lock_renewal_timer = LazyIntervalTimer(
            lambda: float(config.MATCHMAKER_LOCK_RENEWAL_INTERVAL),
            self._renew_player_locks,
            start=True,
        )

    async def shutdown(self) -> None:
        if self._lock_renewal_timer is not None:
            self._lock_renewal_timer.stop()
            self._lock_renewal_timer = None

    async def update_data(self) -> None:
        async with self._db.acquire() as conn:
            map_pool_maps = await self.fetch_map_pools(conn)
            db_queues = await self.fetch_matchmaker_queues(conn)

        for name, info in db_queues.items():
            if name not in self.queues:
                queue = MatchmakerQueue(
                    self.game_service,
                    self.on_match_found,
                    name=name,
                    queue_id=info["id"],
                    featured_mod=info["mod"],
                    featured_mod_id=info["mod_id"],
                    rating_type=info["rating_type"],
                    leaderboard_id=info["leaderboard_id"],
                    team_size=info["team_size"],
                    params=info.get("params")
                )
                self.queues[name] = queue
                queue.initialize()
            else:
                queue = self.queues[name]
                queue.featured_mod = info["mod"]
                queue.featured_mod_id = info["mod_id"]
                queue.rating_type = info["rating_type"]
                queue.leaderboard_id = info["leaderboard_id"]
                queue.team_size = info["team_size"]
                queue.rating_peak = await self.fetch_rating_peak(info["rating_type"])
            queue.map_pools.clear()
            for matchmaker_queue_map_pool_id, map_pool_id, min_rating, max_rating, veto_tokens_per_player, max_tokens_per_map, minimum_maps_after_veto in info["map_pools"]:
                map_pool_name, map_list = map_pool_maps[map_pool_id]
                if not map_list:
                    self._logger.warning(
                        "Map pool '%s' is empty! Some %s games will "
                        "likely fail to start!",
                        map_pool_name,
                        name
                    )
                queue.add_map_pool(
                    MatchmakerQueueMapPool(
                        matchmaker_queue_map_pool_id,
                        MapPool(map_pool_id, map_pool_name, cast(list[MapPoolMap], map_list)),
                        min_rating,
                        max_rating,
                        veto_tokens_per_player,
                        max_tokens_per_map,
                        minimum_maps_after_veto
                    )
                )
        # Remove queues that don't exist anymore
        for queue_name in list(self.queues.keys()):
            if queue_name not in db_queues:
                self.queues[queue_name].shutdown()
                del self.queues[queue_name]

        affected_players = self.veto_service.update_pools_veto_config(self.queues)
        for player in affected_players:
            self.cancel_search(player)

    async def fetch_map_pools(self, conn) -> dict[int, tuple[str, list[Map]]]:
        result = await conn.execute(
            select(
                map_pool.c.id,
                map_pool.c.name,
                map_pool_map_version.c.id.label("map_pool_map_version_id"),
                map_pool_map_version.c.weight,
                map_pool_map_version.c.map_params,
                map_version.c.id.label("map_id"),
                map_version.c.folder_name,
                map_version.c.ranked,
            ).select_from(
                map_pool.outerjoin(map_pool_map_version)
                .outerjoin(map_version)
            )
        )
        map_pool_maps: dict[int, tuple[str, list[Map]]] = {}
        for row in result:
            id_ = row.id
            name = row.name
            if id_ not in map_pool_maps:
                map_pool_maps[id_] = (name, list())
            _, map_list = map_pool_maps[id_]
            if row.map_id is not None:
                map_list.append(
                    Map(
                        id=row.map_id,
                        map_pool_map_version_id=row.map_pool_map_version_id,
                        folder_name=row.folder_name,
                        ranked=row.ranked,
                        weight=row.weight,
                    )
                )
            elif row.map_params is not None:
                try:
                    params = json.loads(row.map_params)
                    map_type = params["type"]
                    if map_type == "neroxis":
                        map_list.append(
                            NeroxisGeneratedMap.of(params, row.weight, row.map_pool_map_version_id)
                        )
                    else:
                        self._logger.warning(
                            "Unsupported map type %s in pool %s",
                            map_type,
                            row.id
                        )

                except Exception:
                    self._logger.warning(
                        "Failed to load map in map pool %d. "
                        "Parameters are '%s'",
                        row.id,
                        row.map_params,
                        exc_info=True
                    )

        return map_pool_maps

    async def fetch_matchmaker_queues(self, conn):
        result = await conn.execute(
            select(
                matchmaker_queue.c.id,
                matchmaker_queue.c.technical_name,
                matchmaker_queue.c.team_size,
                matchmaker_queue.c.params,
                matchmaker_queue_map_pool.c.id.label("matchmaker_queue_map_pool_id"),
                matchmaker_queue_map_pool.c.map_pool_id,
                matchmaker_queue_map_pool.c.min_rating,
                matchmaker_queue_map_pool.c.max_rating,
                matchmaker_queue_map_pool.c.veto_tokens_per_player,
                matchmaker_queue_map_pool.c.max_tokens_per_map,
                matchmaker_queue_map_pool.c.minimum_maps_after_veto,
                game_featuredMods.c.id.label("mod_id"),
                game_featuredMods.c.gamemod,
                leaderboard.c.id.label("leaderboard_id"),
                leaderboard.c.technical_name.label("rating_type")
            )
            .select_from(
                matchmaker_queue
                .join(matchmaker_queue_map_pool)
                .join(game_featuredMods)
                .join(leaderboard)
            ).where(matchmaker_queue.c.enabled == true())
        )
        # So we don't log the same error multiple times when a queue has several
        # map pools
        errored = set()
        matchmaker_queues: dict[str, dict[str, Any]] = defaultdict(
            lambda: defaultdict(list),
        )
        for row in result:
            name = row.technical_name
            if name in errored:
                continue
            info = matchmaker_queues[name]
            try:
                info["id"] = row.id
                info["mod"] = row.gamemod
                info["mod_id"] = row.mod_id
                info["rating_type"] = row.rating_type
                info["leaderboard_id"] = row.leaderboard_id
                info["team_size"] = row.team_size
                info["params"] = json.loads(row.params) if row.params else None
                info["map_pools"].append((
                    row.matchmaker_queue_map_pool_id,
                    row.map_pool_id,
                    row.min_rating,
                    row.max_rating,
                    row.veto_tokens_per_player,
                    row.max_tokens_per_map,
                    row.minimum_maps_after_veto
                ))
            except Exception:
                self._logger.warning(
                    "Unable to load queue '%s'!",
                    name,
                    exc_info=True
                )
                del matchmaker_queues[name]
                errored.add(name)
        return matchmaker_queues

    async def fetch_rating_peak(self, rating_type):
        async with self._db.acquire() as conn:
            result = await conn.execute(
                select(
                    leaderboard_rating_journal.c.rating_mean_before,
                    leaderboard_rating_journal.c.rating_deviation_before
                )
                .select_from(leaderboard_rating_journal.join(leaderboard))
                .where(leaderboard.c.technical_name == rating_type)
                .order_by(leaderboard_rating_journal.c.id.desc())
                .limit(1000)
            )
            rows = result.fetchall()
            rowcount = len(rows)

            rating_peak = 1000.0
            if rowcount > 0:
                rating_peak = statistics.mean(
                    row.rating_mean_before - 3 * row.rating_deviation_before for row in rows
                )
            metrics.leaderboard_rating_peak.labels(rating_type).set(rating_peak)

            if rowcount < 100:
                self._logger.warning(
                    "Could only fetch %s ratings for %s queue.",
                    rowcount,
                    rating_type
                )

            if rating_peak < 600 or rating_peak > 1200:
                self._logger.warning(
                    "Estimated rating peak for %s is %s. This could lead to issues with matchmaking.",
                    rating_type,
                    rating_peak
                )
            else:
                self._logger.info(
                    "Estimated rating peak for %s is %s.",
                    rating_type,
                    rating_peak
                )

            return rating_peak

    def start_search(
        self,
        players: list[Player],
        queue_name: str,
        on_matched: OnMatchedCallback = lambda _1, _2: None
    ):
        if not self._allow_new_searches:
            raise DisabledError()

        timeouts = self.violation_service.get_violations(players)
        if timeouts:
            self._logger.debug("timeouts: %s", timeouts)
            times = [
                {
                    "player": p.id,
                    "expires_at": violation.get_ban_expiration().isoformat()
                }
                for p, violation in timeouts.items()
            ]
            for player in players:
                player.write_message({
                    "command": "search_timeout",
                    "timeouts": times
                })
                # TODO: Do we need this or is `search_timeout` enough?
                player.write_message({
                    "command": "search_info",
                    "queue_name": queue_name,
                    "state": "stop"
                })
                # For compatibility with clients that don't understand
                # `search_timeout` only. This may be removed at any time.
                if len(times) == 1:
                    s = ""
                    are = "is"
                else:
                    s = "s"
                    are = "are"
                names = ", ".join(p.login for p in timeouts)
                max_time = humanize.naturaldelta(
                    max(
                        timeouts.values(),
                        key=lambda v: v.get_ban_expiration()
                    ).get_remaining()
                )
                # DEPRECATED: Use `search_timeout` instead
                player.write_message({
                    "command": "notice",
                    "style": "info",
                    "text": f"Player{s} {names} {are} timed out for {max_time}"
                })
            return
        # Cancel any existing searches that players have for this queue
        for player in players:
            if queue_name in self._searches[player]:
                self._cancel_search(player, queue_name)

        queue = self.queues[queue_name]
        search = Search(
            players,
            rating_type=queue.rating_type,
            on_matched=on_matched
        )

        for player in players:
            player.state = PlayerState.SEARCHING_LADDER

            self.write_rating_progress(player, queue.rating_type)

            player.write_message({
                "command": "search_info",
                "queue_name": queue_name,
                "state": "start"
            })

            self._searches[player][queue_name] = search

        self._logger.info("%s started searching for %s", search, queue_name)

        asyncio.create_task(self._lock_and_search(search, queue))

    async def _lock_and_search(
        self,
        search: Search,
        queue: MatchmakerQueue
    ) -> None:
        """
        Lock the searching players in the game service, so they can't join
        another game while they wait for a match, then enter the search into
        the queue.
        """
        results = await asyncio.gather(*(
            self._acquire_player_lock(player, search)
            for player in search.players
        ))
        if search.is_cancelled:
            # Whoever cancelled the search released the locks
            return

        if not all(results):
            rejected_players = [
                player
                for player, accepted in zip(search.players, results)
                if accepted is False
            ]
            self._logger.info(
                "%s could not search for %s: unable to lock %s",
                search,
                queue.name,
                [
                    player
                    for player, accepted in zip(search.players, results)
                    if not accepted
                ]
            )
            if rejected_players:
                names = ", ".join(player.login for player in rejected_players)
                text = (
                    f"Unable to join the {queue.name} queue: {names} "
                    "can't be matched while in another game."
                )
            else:
                text = (
                    f"Unable to join the {queue.name} queue right now. "
                    "Please try again later."
                )
            for player in search.players:
                player.write_message({
                    "command": "notice",
                    "style": "info",
                    "text": text
                })
            initiator = search.players[0]
            if self._searches[initiator].get(queue.name) is search:
                self._cancel_search(initiator, queue.name)
            return

        await queue.search(search)

    async def _acquire_player_lock(
        self,
        player: Player,
        search: Search
    ) -> Optional[bool]:
        """
        # Returns
        Whether the game service locked the player, or None if it couldn't be
        asked.
        """
        async with self._player_request_lock(player):
            if search.is_cancelled:
                return None
            try:
                return await self.game_service_client.acquire_player_lock(
                    player.id,
                    config.MATCHMAKER_GAME_TYPE,
                    int(config.MATCHMAKER_LOCK_EXPIRY)
                )
            except GameServiceError:
                self._logger.warning(
                    "Unable to lock %s for matchmaking", player, exc_info=True
                )
                return None

    def _schedule_player_lock_release(self, player: Player) -> None:
        asyncio.create_task(self._release_player_lock(player))

    async def _release_player_lock(self, player: Player) -> None:
        async with self._player_request_lock(player):
            # The player may have started searching again, or been matched, by
            # the time it is their turn
            if (
                self._searches.get(player)
                or player.state is PlayerState.STARTING_AUTOMATCH
            ):
                return
            try:
                await self.game_service_client.release_player_lock(
                    player.id,
                    config.MATCHMAKER_GAME_TYPE
                )
            except GameServiceError:
                self._logger.warning(
                    "Unable to release matchmaking lock of %s, it will expire",
                    player,
                    exc_info=True
                )

    async def _renew_player_locks(self) -> None:
        searching_players = [
            player for player, searches in self._searches.items() if searches
        ]
        await asyncio.gather(*(
            self._renew_player_lock(player) for player in searching_players
        ))

    async def _renew_player_lock(self, player: Player) -> None:
        async with self._player_request_lock(player):
            if not self._searches.get(player):
                return
            try:
                accepted = await self.game_service_client.acquire_player_lock(
                    player.id,
                    config.MATCHMAKER_GAME_TYPE,
                    int(config.MATCHMAKER_LOCK_EXPIRY)
                )
            except GameServiceError:
                # The lock outlives a few missed renewals, so keep searching
                self._logger.warning(
                    "Unable to renew matchmaking lock of %s",
                    player,
                    exc_info=True
                )
                return

        if not accepted and self._searches.get(player):
            # The lock expired and the player joined another game meanwhile
            self._logger.info(
                "Game service refused to renew matchmaking lock of %s, "
                "cancelling their searches",
                player
            )
            self.cancel_search(player)

    def _player_request_lock(self, player: Player) -> asyncio.Lock:
        lock = self._player_request_locks.get(player.id)
        if lock is None:
            lock = asyncio.Lock()
            self._player_request_locks[player.id] = lock
        return lock

    def cancel_search(
        self,
        initiator: Player,
        queue_name: Optional[str] = None
    ) -> None:
        if queue_name is None:
            queue_names = list(self._searches[initiator].keys())
        else:
            queue_names = [queue_name]

        for queue_name in queue_names:
            self._cancel_search(initiator, queue_name)

    def _cancel_search(self, initiator: Player, queue_name: str) -> None:
        """
        Cancel search for a specific player/queue.
        """
        cancelled_search = self._clear_search(initiator, queue_name)
        if cancelled_search is None:
            self._logger.debug(
                "Ignoring request to cancel a search that does not exist: "
                "%s, %s",
                initiator,
                queue_name
            )
            return
        cancelled_search.cancel()

        for player in cancelled_search.players:
            player.write_message({
                "command": "search_info",
                "queue_name": queue_name,
                "state": "stop"
            })
            if not self._searches[player]:
                if player.state == PlayerState.SEARCHING_LADDER:
                    player.state = PlayerState.IDLE
                self._schedule_player_lock_release(player)
        self._logger.info(
            "%s stopped searching for %s", cancelled_search, queue_name
        )

    def _clear_search(
        self,
        initiator: Player,
        queue_name: str
    ) -> Optional[Search]:
        """
        Remove a search from the searches dictionary.

        Does NOT cancel the search.
        """
        search = self._searches[initiator].get(queue_name)

        if search is not None:
            for player in search.players:
                del self._searches[player][queue_name]

        return search

    def write_rating_progress(self, player: Player, rating_type: str) -> None:
        if player not in self._informed_players:
            self._informed_players.add(player)
            _, deviation = player.ratings[rating_type]

            if deviation > 490:
                player.write_message({
                    "command": "notice",
                    "style": "info",
                    "text": (
                        "<i>Welcome to the matchmaker</i><br><br><b>The "
                        "matchmaking system needs to calibrate your skill level; "
                        "your first few games may be more imbalanced as the "
                        "system attempts to learn your capability as a player."
                        "</b><br><b>"
                        "Afterwards, you'll be more reliably matched up with "
                        "people of your skill level: so don't worry if your "
                        "first few games are uneven. This will improve as you "
                        "play!</b>"
                    )
                })

    def on_match_found(
        self,
        s1: Search,
        s2: Search,
        queue: MatchmakerQueue
    ) -> None:
        """
        Callback for when a match is generated by a matchmaker queue.

        NOTE: This function is called while the matchmaker search lock is held,
        so it should only perform fast operations.
        """
        try:
            msg = {"command": "match_found", "queue_name": queue.name}

            for player in s1.players + s2.players:
                player.state = PlayerState.STARTING_AUTOMATCH
                player.write_message(msg)

                # Cancel any other searches
                queue_names = list(
                    name for name in self._searches[player].keys()
                    if name != queue.name
                )
                for queue_name in queue_names:
                    self._cancel_search(player, queue_name)

                self._clear_search(player, queue.name)

            asyncio.create_task(self.start_game(s1.players, s2.players, queue))
        except Exception:
            self._logger.exception(
                "Error processing match between searches %s, and %s",
                s1, s2
            )

    def start_game(
        self,
        team1: list[Player],
        team2: list[Player],
        queue: MatchmakerQueue
    ) -> Coroutine[Any, Any, None]:
        # We want assertion errors to trigger when the caller attempts to
        # create the async function, not when the function starts executing.
        assert len(team1) == len(team2)

        return self._start_game(team1, team2, queue)

    async def _start_game(
        self,
        team1: list[Player],
        team2: list[Player],
        queue: MatchmakerQueue
    ) -> None:
        self._logger.debug(
            "Starting %s game between %s and %s",
            queue.name,
            [p.login for p in team1],
            [p.login for p in team2]
        )
        all_players = team1 + team2
        game_id: Optional[int] = None
        launched = False
        try:
            host = team1[0]

            played_map_ids = await self.get_game_history(
                all_players,
                queue.id,
                limit=config.LADDER_ANTI_REPETITION_LIMIT
            )

            def get_displayed_rating(player: Player) -> float:
                return player.ratings[queue.rating_type].displayed()

            ratings = (get_displayed_rating(player) for player in all_players)
            func = MAP_POOL_RATING_SELECTION_FUNCTIONS.get(
                config.MAP_POOL_RATING_SELECTION,
                statistics.mean
            )
            rating = func(ratings)

            map_pool = queue.get_map_pool_for_rating(rating)
            if not map_pool:
                raise RuntimeError(f"No map pool available for rating {rating}!")

            self._logger.debug(
                "queue.map_pools[map_pool.id]: %s",
                queue.map_pools[map_pool.id],
            )
            initial_weights = self.veto_service.generate_initial_weights_for_match(
                all_players,
                queue.map_pools[map_pool.id],
            )
            self._logger.debug(
                "initial_weights: %s",
                initial_weights,
            )
            game_map = map_pool.choose_map(played_map_ids, initial_weights)

            self._logger.debug("game_map: %s", game_map)

            title = game_name(team1, team2)
            team1 = sorted(team1, key=get_displayed_rating)
            team2 = sorted(team2, key=get_displayed_rating)

            # Shuffle the teams such that direct opponents remain the same
            zipped_teams = list(zip(team1, team2))
            random.shuffle(zipped_teams)

            player_slots = [
                # FA uses lua and lua arrays are 1-indexed.
                # Team is 2 if even, 3 if odd
                PlayerSlot(player, map_position=i + 1, team=(i % 2) + 2)
                for i, player in enumerate(
                    player for pair in zipped_teams for player in pair
                )
            ]

            game_id = await self.launch_match(
                queue,
                title,
                game_map.folder_name,
                host,
                player_slots
            )
            await self.wait_until_launched(
                game_id,
                [slot.player for slot in player_slots]
            )
            launched = True
            self._logger.debug("Ladder game %s launched successfully", game_id)
            metrics.matches.labels(queue.name, MatchLaunch.SUCCESSFUL).inc()
        except Exception as e:
            abandoning_players: list[Player] = []
            if isinstance(e, GameLaunchFailedError):
                self._logger.info(
                    "Ladder game %s failed to start! Players %s did not "
                    "connect or closed their game",
                    e.game_id,
                    e.players
                )
                game_id = e.game_id
                metrics.matches.labels(queue.name, MatchLaunch.TIMED_OUT).inc()
                abandoning_players = e.players
            elif isinstance(e, NotConnectedError):
                self._logger.info(
                    "Ladder game failed to start! Players %s are not connected",
                    e.players
                )
                metrics.matches.labels(queue.name, MatchLaunch.TIMED_OUT).inc()
                abandoning_players = e.players
            elif isinstance(e, GameLaunchRejectedError):
                self._logger.warning(
                    "Ladder game failed to start! Game service rejected the "
                    "launch for %s",
                    all_players
                )
                metrics.matches.labels(queue.name, MatchLaunch.ERRORED).inc()
            elif isinstance(e, (GameServiceError, asyncio.TimeoutError)):
                self._logger.warning(
                    "Ladder game %s failed to start! No answer from the game "
                    "service",
                    game_id,
                    exc_info=True
                )
                metrics.matches.labels(queue.name, MatchLaunch.ERRORED).inc()
            else:
                self._logger.exception("Ladder game %s failed to start", game_id)
                metrics.matches.labels(queue.name, MatchLaunch.ERRORED).inc()

            msg = {"command": "match_cancelled", "game_id": game_id}
            for player in all_players:
                player.write_message(msg)

            if abandoning_players:
                self._logger.info(
                    "Players failed to connect: %s",
                    abandoning_players
                )
                self.violation_service.register_violations(abandoning_players)
        finally:
            # The game service tracks whether the players are in a game from
            # here on, and refuses their matchmaker locks while they are.
            for player in all_players:
                if player.state is PlayerState.STARTING_AUTOMATCH:
                    player.state = PlayerState.IDLE
                if not launched:
                    # The launch may not have been sent to consume the locks
                    self._schedule_player_lock_release(player)

        if launched and game_id is not None:
            await self._record_matchmaker_game(queue, game_id)

    async def launch_match(
        self,
        queue: MatchmakerQueue,
        title: str,
        map_name: str,
        host: Player,
        player_slots: list["PlayerSlot"]
    ) -> int:
        """
        Ask the game service to launch the game. The launch consumes the
        players' matchmaker locks, and the game service sends the players the
        launch message.

        # Returns
        The id of the game the game service accepted.

        # Errors
        - `NotConnectedError` if a player has no connection to launch from
        - `GameLaunchRejectedError` if the game service rejected the launch
        - `GameServiceError` if the game service didn't answer
        """
        players = [slot.player for slot in player_slots]
        not_connected = []
        launch_parameters = []
        for slot in player_slots:
            # The connection is a weak reference, so read it only once
            connection = slot.player.lobby_connection
            if connection is None:
                not_connected.append(slot.player)
                continue

            launch_parameters.append(PlayerLaunchParameters(
                session_id=connection.session,
                player_id=slot.player.id,
                map_position=slot.map_position,
                team=slot.team,
                faction=slot.player.faction.name,
            ))

        if not_connected:
            raise NotConnectedError(not_connected)

        if queue.featured_mod_id is None or queue.leaderboard_id is None:
            raise RuntimeError(
                f"Queue {queue.name} has no featured mod or leaderboard id"
            )
        game_options = {
            key: str(value)
            for key, value in (queue.get_game_options() or {}).items()
        }

        # Wait for the players' pending lock requests, so that a renewal can't
        # reach the game service after the launch consumed the lock.
        async with contextlib.AsyncExitStack() as stack:
            for player in sorted(players, key=lambda p: p.id):
                await stack.enter_async_context(
                    self._player_request_lock(player)
                )
            game_id = await self.game_service_client.request_game_launch(
                game_title=title,
                map_name=map_name,
                game_type=config.MATCHMAKER_GAME_TYPE,
                game_options=game_options,
                leaderboard_id=queue.leaderboard_id,
                featured_mod_id=queue.featured_mod_id,
                host_id=host.id,
                players=launch_parameters,
            )

        return game_id

    async def wait_until_launched(
        self,
        game_id: int,
        players: list[Player]
    ) -> None:
        """
        Wait until the game service reports that all players joined the game.

        # Errors
        - `GameLaunchFailedError` if players didn't join the game in time
        - `asyncio.TimeoutError` if the game service didn't report the result
        """
        result = await self.game_service_client.wait_for_launch_result(
            game_id,
            float(config.MATCHMAKER_LAUNCH_RESULT_TIMEOUT)
        )
        if isinstance(result, GameLaunchFailure):
            raise GameLaunchFailedError(
                game_id,
                [
                    player for player in players
                    if player.id in result.failed_player_ids
                ]
            )

    async def _record_matchmaker_game(
        self,
        queue: MatchmakerQueue,
        game_id: int
    ) -> None:
        # The game service writes the game_stats row before it reports the
        # launch, so the row this references exists.
        try:
            async with self._db.acquire() as conn:
                await conn.execute(
                    matchmaker_queue_game.insert().values(
                        matchmaker_queue_id=queue.id,
                        game_stats_id=game_id,
                    )
                )
        except Exception:
            self._logger.exception(
                "Unable to record game %s as a %s game",
                game_id,
                queue.name
            )

    async def get_game_history(
        self,
        players: list[Player],
        queue_id: int,
        limit: int = 3
    ) -> list[int]:
        async with self._db.acquire() as conn:
            result = []
            for player in players:
                query = select(
                    game_stats.c.mapId,
                ).select_from(
                    game_player_stats
                    .join(game_stats)
                    .join(matchmaker_queue_game)
                ).where(
                    and_(
                        game_player_stats.c.playerId == player.id,
                        game_stats.c.startTime >= func.DATE_SUB(
                            func.now(),
                            text("interval 1 day")
                        ),
                        matchmaker_queue_game.c.matchmaker_queue_id == queue_id
                    )
                ).order_by(
                    game_stats.c.startTime.desc(),
                    # Timestamps only have second resolution, so for this to
                    # work correctly in the unit tests we also need id
                    game_stats.c.id.desc()
                ).limit(limit)

                result.extend([
                    row.mapId for row in await conn.execute(query)
                ])
        return result

    def on_connection_lost(self, conn: "LobbyConnection") -> None:
        if not conn.player:
            return

        player = conn.player
        self.cancel_search(player)
        del self._searches[player]
        if player in self._informed_players:
            self._informed_players.remove(player)

    async def graceful_shutdown(self):
        self._allow_new_searches = False

        for queue in self.queues.values():
            queue.shutdown()

        for player, searches in self._searches.items():
            for queue_name in list(searches.keys()):
                self._cancel_search(player, queue_name)


class PlayerSlot(NamedTuple):
    player: Player
    map_position: int
    team: int


class NotConnectedError(asyncio.TimeoutError):
    def __init__(self, players: list[Player]):
        self.players = players


class GameLaunchFailedError(Exception):
    """The game service could not start the game because players failed"""

    def __init__(self, game_id: int, players: list[Player]):
        self.game_id = game_id
        self.players = players
