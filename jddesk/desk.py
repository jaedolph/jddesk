"""Modules for controlling the desk."""

import logging
import signal
import sys
import asyncio
from types import FrameType
from typing import Any, Optional

import socketio
from bleak import BleakClient
from bleak.exc import BleakError
from bleak.backends.characteristic import BleakGATTCharacteristic
from twitchAPI.twitch import Twitch
from twitchAPI.eventsub.websocket import EventSubWebsocket
from twitchAPI.object.eventsub import ChannelPointsCustomRewardRedemptionAddEvent, ChannelCheerEvent
from twitchAPI.type import CustomRewardRedemptionStatus, TwitchAPIException
from twitchAPI.helper import first

from jddesk import common
from jddesk.config import DeskConfig

# time in seconds to wait between each run loop
POLL_INTERVAL = 1
# number of times to send the height query to the desk on startup
HEIGHT_QUERY_ATTEMPTS = 3
# time in seconds to wait for the desk to reply to a height query
HEIGHT_QUERY_TIMEOUT = 1
# time in seconds to wait for the controller to shut down when the console window is closed on
# Windows (Windows kills the process after about 5 seconds)
CONSOLE_CLOSE_TIMEOUT = 4
# Windows console control events for the console window closing, the user logging off and the
# system shutting down
CONSOLE_CLOSE_EVENTS = (2, 5, 6)

LOG = logging.getLogger("jddesk")


class FatalException(Exception):
    """Custom exception when the controller fails and can't recover."""


# pylint: disable=too-many-instance-attributes
class DeskController:
    """Controls the desk via bluetooth based on events from Twitch.

    If a reward is queued it will send commands to the desk's bluetooth control unit to move the
    desk to a standing or sitting position.

    The controller will also deal with marking rewards as redeemed or refunding points if the reward
    cannot be fulfilled e.g. if a user redeems "Change to Standing Desk" and the desk is already in
    the standing position.

    The controller can also support listening for bits events.

    :param config: DeskConfig object holding the configuration for the DeskController
    """

    def __init__(
        self,
        config: DeskConfig,
    ) -> None:
        self.config = config

        self.height = self.config.desk_height_sitting
        self.state = common.STATE_SITTING
        # set to True once the actual height of the desk has been received or assumed
        self.height_known = False
        # set while waiting for a reply to a height query
        self.height_received: Optional[asyncio.Event] = None

        self.client = BleakClient(self.config.controller_mac)

        if self.config.display_server_enabled:
            self.sio_client = socketio.Client(reconnection=False)

        self.running = False
        self.twitch = None
        self.broadcaster_id = None
        self.desk_up_reward_id = None
        self.desk_down_reward_id = None
        self.eventsub = None
        self.reconnect_bluetooth_required = False
        self.reconnect_display_server_required = False
        # task running run(), cancelled by request_exit() to stop the controller
        self.main_task: Optional[asyncio.Task[Any]] = None
        self.exit_requested = False
        self.shutdown_task: Optional[asyncio.Task[None]] = None
        # reference to the Windows console control handler (must not be garbage collected)
        self.console_ctrl_handler: Any = None

    def configure_signal_handlers(self) -> None:
        """Ensure graceful shutdown is handled when the controller is asked to stop.

        On Linux this handles SIGINT and SIGTERM. On Windows this handles Ctrl+C, Ctrl+Break and the
        console window being closed.
        """
        LOG.debug("configuring signal handlers")
        loop = asyncio.get_running_loop()

        if sys.platform == "win32":
            self._configure_windows_signal_handlers(loop)
            return

        try:
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, self.request_exit)
        except NotImplementedError:
            LOG.debug("signal handlers are not supported on this platform")

    def _configure_windows_signal_handlers(self, loop: asyncio.AbstractEventLoop) -> None:
        """Ensure graceful shutdown is handled on Windows.

        ``loop.add_signal_handler()`` is not implemented on Windows, so Ctrl+C and Ctrl+Break are
        handled using ``signal.signal()`` instead. Closing the console window (or logging off or
        shutting down) does not raise a signal, so a console control handler is registered to
        handle those events.

        :param loop: the event loop the controller is running in
        """
        if sys.platform != "win32":
            return

        # pylint: disable=import-outside-toplevel
        import ctypes
        from ctypes import wintypes

        def signal_handler(signum: int, frame: Optional[FrameType]) -> None:
            del frame
            LOG.debug("received signal %s", signum)
            loop.call_soon_threadsafe(self.request_exit)

        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGBREAK, signal_handler)  # pylint: disable=no-member

        def console_ctrl_handler(event: int) -> bool:
            # Ctrl+C and Ctrl+Break are left to the signal handlers above
            if event not in CONSOLE_CLOSE_EVENTS:
                return False
            LOG.debug("received console control event %s", event)
            # Windows terminates the process as soon as this handler returns, so wait for the
            # controller to finish shutting down first.
            future = asyncio.run_coroutine_threadsafe(self.shutdown(), loop)
            try:
                future.result(timeout=CONSOLE_CLOSE_TIMEOUT)
            except Exception as exp:  # pylint: disable=broad-exception-caught
                LOG.error("failed to shut down controller cleanly: %s", repr(exp))
            return True

        handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
        # keep a reference to the handler so it doesn't get garbage collected
        self.console_ctrl_handler = handler_type(console_ctrl_handler)
        if not ctypes.windll.kernel32.SetConsoleCtrlHandler(self.console_ctrl_handler, True):
            LOG.debug("could not set console control handler: %s", ctypes.WinError())

    def request_exit(self) -> None:
        """Stop the controller in response to a signal.

        This interrupts ``run()``, which then shuts the controller down and returns so the program
        can exit once the event loop has finished.
        """
        if self.exit_requested:
            return
        self.exit_requested = True
        self.running = False
        # interrupt startup or the run loop, unless a shutdown is already in progress
        if self.main_task is not None and self.shutdown_task is None:
            self.main_task.cancel()

    async def shutdown(self) -> None:
        """Stop the controller and close its connections.

        Can be called multiple times. Subsequent calls wait for the first shutdown to finish.
        """
        self.running = False
        if self.shutdown_task is None:
            self.shutdown_task = asyncio.create_task(self._close_connections())
        await asyncio.shield(self.shutdown_task)

    async def _close_connections(self) -> None:
        """Close the connections to Twitch and the display server."""
        if self.eventsub:
            LOG.info("stopping eventsub...")
            try:
                await self.eventsub.stop()
            except Exception as exp:  # pylint: disable=broad-exception-caught
                LOG.error("failed to stop eventsub: %s", repr(exp))
        if self.twitch:
            LOG.info("disconnecting from twitch api...")
            try:
                await self.twitch.close()
            except Exception as exp:  # pylint: disable=broad-exception-caught
                LOG.error("failed to disconnect from twitch api: %s", repr(exp))
        if self.config.display_server_enabled:
            LOG.info("disconnecting from display server...")
            self.sio_client.disconnect()
        LOG.info("controller shutting down")

    def on_notification(self, sender: BleakGATTCharacteristic, data: bytearray) -> None:
        """Keep track of the desk height in realtime by listening for GATT notifications.

        If a notification is received for a height update (seems to happen constantly when the desk
        is moving), we use the callback function to update the web app display.

        :param sender: GATT characteristic of the notification
        :param data: data in the notification
        """
        del sender

        height_new = common.get_height_in_cm(data)
        if height_new is None:
            LOG.debug("ignoring non-height notification: %s", data.hex())
            return

        LOG.debug("height=%s height_new=%s", self.height, height_new)
        if not self.height_known:
            # This is the first height reading (e.g. the reply to the height query sent on
            # startup) so there is nothing to compare against. Assume the desk is stationary.
            self.state = self.get_stationary_state(height_new)
            self.height_known = True
        elif height_new > self.height:
            # If height is increasing the desk is moving up.
            self.state = common.STATE_GOING_UP
        elif height_new < self.height:
            # If height is decreasing the desk is moving down.
            self.state = common.STATE_GOING_DOWN
        else:
            self.state = self.get_stationary_state(height_new)

        self.height = height_new
        LOG.debug("state=%s", self.state)
        if self.height_received is not None:
            self.height_received.set()
        if self.config.display_server_enabled:
            self.display_height()

    def get_stationary_state(self, height: float) -> str:
        """Work out the state of the desk based on its height, assuming it is not moving.

        :param height: current height of the desk in cm
        :return: the state of the desk
        """
        if height > self.config.desk_height_standing - 2:
            # If the desk is close to standing position, assume we are standing.
            return common.STATE_STANDING
        if height < self.config.desk_height_sitting + 2:
            # If the desk is close to sitting position, assume we are sitting.
            return common.STATE_SITTING
        # If the desk is somewhere between the sitting and standing position, it probably got
        # stuck or manually stopped so mark it as stopped.
        return common.STATE_STOPPED

    async def query_height(self) -> bool:
        """Ask the desk for its current height.

        The desk replies with a height notification which is handled by ``on_notification``, so
        notifications must already be enabled before calling this.

        :return: True if a height was received from the desk, False otherwise
        """
        self.height_received = asyncio.Event()
        try:
            for attempt in range(1, HEIGHT_QUERY_ATTEMPTS + 1):
                LOG.debug("querying desk height (attempt %s)", attempt)
                await self.client.write_gatt_char(
                    self.config.data_in_uuid, common.DESK_GET_HEIGHT_GATT_CMD
                )
                try:
                    await asyncio.wait_for(self.height_received.wait(), HEIGHT_QUERY_TIMEOUT)
                    return True
                except asyncio.TimeoutError:
                    LOG.debug("no height received from desk")
        finally:
            self.height_received = None

        return False

    async def initialise_desk_state(self) -> None:
        """Work out the current height and state of the desk.

        The desk is asked for its current height. If the desk does not reply, it is moved to the
        sitting position so the height and state are known.

        :raises BleakError: when there is an issue communicating with the desk
        :raises OSError: when there is an issue communicating with the desk
        """
        height_detection = self.config.desk_height_detection_enabled
        height_read = False
        try:
            # notifications are needed to receive the reply to the height query
            await self.client.start_notify(self.config.data_out_uuid, self.on_notification)
            height_read = await self.query_height()
        except (BleakError, OSError) as exp:
            # if height detection is disabled, notifications may not be supported by the desk
            if height_detection:
                raise
            LOG.debug("failed to read desk height: %s", exp)

        if height_read:
            LOG.info("desk height is %scm (%s)", self.height, self.state)
        else:
            LOG.warning("could not read desk height, ensuring desk is in sitting position...")
            # the height is now assumed to be the sitting height
            self.height_known = True
            await self.move_desk_down()

        if not height_detection:
            try:
                await self.client.stop_notify(self.config.data_out_uuid)
            except (BleakError, OSError) as exp:
                LOG.debug("failed to stop notifications: %s", exp)

    async def callback_bits(self, data: ChannelCheerEvent) -> None:
        """Callback for bit redemptions that moves desk according to the message.

        :param data: data of the pubsub message
        """
        bits_used = data.event.bits
        chat_message = data.event.message
        user = data.event.user_name
        if not user:
            user = "anonymous"

        if bits_used < self.config.min_bits:
            LOG.info("Not enough bits to move desk")
            return

        if common.DESK_UP_BITS_COMMAND in chat_message.split(" "):
            LOG.info("%s command found", common.DESK_UP_BITS_COMMAND)
            LOG.info("%s is moving desk up", user)
            await self.move_desk_up()
        elif common.DESK_DOWN_BITS_COMMAND in chat_message.split(" "):
            LOG.info("%s command found", common.DESK_DOWN_BITS_COMMAND)
            LOG.info("%s is moving desk down", user)
            await self.move_desk_down()
        elif common.DESK_GENERIC_BITS_COMMAND in chat_message.split(" "):
            # this will only work reliably if height detection is enabled
            LOG.info("%s command found", common.DESK_GENERIC_BITS_COMMAND)
            if self.state in (common.STATE_GOING_DOWN, common.STATE_SITTING):
                LOG.info("%s is moving desk up", user)
                await self.move_desk_up()
            elif self.state in (common.STATE_GOING_UP, common.STATE_STANDING):
                LOG.info("%s is moving desk down", user)
                await self.move_desk_down()
        else:
            LOG.info("No desk command found in bits message")

    async def callback_channel_points(
        self, data: ChannelPointsCustomRewardRedemptionAddEvent
    ) -> None:
        """Callback for channel point redemptions that moves desk according to the reward redeemed.

        :param data: data of the pubsub message
        """
        reward_id = data.event.reward.id
        redemption_id = data.event.id
        user = data.event.user_name

        if reward_id == self.desk_up_reward_id:
            await self.handle_desk_up_reward(redemption_id, user)
        if reward_id == self.desk_down_reward_id:
            await self.handle_desk_down_reward(redemption_id, user)

    async def move_desk_up(self) -> None:
        """Sends commands to the desk to move it to the standing position."""

        await self.client.write_gatt_char(self.config.data_in_uuid, common.DESK_STOP_GATT_CMD)
        await asyncio.sleep(1)
        await self.client.write_gatt_char(
            self.config.data_in_uuid,
            common.get_height_set_command(self.config.desk_height_standing),
        )
        self.state = common.STATE_GOING_UP

    async def move_desk_down(self) -> None:
        """Sends commands to the desk to move it to the sitting position."""

        await self.client.write_gatt_char(self.config.data_in_uuid, common.DESK_STOP_GATT_CMD)
        await asyncio.sleep(1)
        await self.client.write_gatt_char(
            self.config.data_in_uuid,
            common.get_height_set_command(self.config.desk_height_sitting),
        )
        self.state = common.STATE_GOING_DOWN

    async def reconnect_bluetooth(self) -> None:
        """Attempts to reconnect to desk via bluetooth."""

        LOG.info("attempting to reconnect to desk via bluetooth...")
        try:
            await self.client.disconnect()
            await asyncio.sleep(1)
            await self.client.connect()
            await asyncio.sleep(1)
            self.reconnect_bluetooth_required = False
        except (BleakError, OSError, TimeoutError) as exp:
            LOG.error("failed to reconnect: %s", exp)
            return

        LOG.info("reconnected successfully")

    async def reconnect_display_server(self) -> None:
        """Attempts to recconect to the display server."""
        try:
            self.sio_client.connect("http://" + self.config.display_server_address)
        except socketio.client.exceptions.SocketIOError as exp:
            LOG.error("failed to reconnect: %s", exp)
            return

        self.reconnect_display_server_required = False
        LOG.info("reconnected to display server")

    def display_height(self) -> None:
        """Sends a height update to the display server."""
        try:
            self.sio_client.emit("height_update", str(self.height))
        except socketio.client.exceptions.SocketIOError:
            LOG.error("failed to connect to display server")
            self.reconnect_display_server_required = True

    async def handle_desk_up_reward(self, redemption_id: str, user: str) -> None:
        """Handle a singular "Change to Standing Desk" channel points redemption.

        :param redemption_id: UUID of the channel points redemption
        :param user: name of the user claiming the redemption
        :raises BTBaseException: when there is an issue communicating with the desk
        """
        assert self.desk_up_reward_id is not None
        # can only refund points if height detection is enabled
        if self.config.desk_height_detection_enabled:
            if self.state in (common.STATE_GOING_UP, common.STATE_STANDING):
                LOG.info("refunding %s (desk moving up or standing already)", user)
                await self.twitch.update_redemption_status(
                    self.broadcaster_id,
                    self.desk_up_reward_id,
                    redemption_id,
                    CustomRewardRedemptionStatus.CANCELED,
                )
                return

        LOG.info("%s is moving desk up", user)
        try:
            await self.move_desk_up()
        except (BleakError, OSError) as exp:
            LOG.error("failed to move desk up: %s", exp)
            self.reconnect_bluetooth_required = True
            LOG.info("refunding %s (failed to move desk)", user)
            await self.twitch.update_redemption_status(
                self.broadcaster_id,
                self.desk_up_reward_id,
                redemption_id,
                CustomRewardRedemptionStatus.CANCELED,
            )
            return

        await self.twitch.update_redemption_status(
            self.broadcaster_id,
            self.desk_up_reward_id,
            redemption_id,
            CustomRewardRedemptionStatus.FULFILLED,
        )

    async def handle_desk_down_reward(self, redemption_id: str, user: str) -> None:
        """Handle a singular "Change to Sitting Desk" channel points redemption.

        :param redemption_id: UUID of the channel points redemption
        :param user: name of the user claiming the redemption
        :raises BTBaseException: when there is an issue communicating with the desk
        """
        assert self.desk_down_reward_id is not None
        # can only refund points if height detection is enabled
        if self.config.desk_height_detection_enabled:
            if self.state in (common.STATE_GOING_DOWN, common.STATE_SITTING):
                LOG.info("refunding %s (desk moving down or sitting already)", user)
                await self.twitch.update_redemption_status(
                    self.broadcaster_id,
                    self.desk_down_reward_id,
                    redemption_id,
                    CustomRewardRedemptionStatus.CANCELED,
                )
                return
        LOG.info("%s is moving desk down", user)
        try:
            await self.move_desk_down()
        except (BleakError, OSError) as exp:
            LOG.error("failed to move desk down: %s", exp)
            self.reconnect_bluetooth_required = True
            LOG.info("refunding %s (failed to move desk)", user)
            await self.twitch.update_redemption_status(
                self.broadcaster_id,
                self.desk_down_reward_id,
                redemption_id,
                CustomRewardRedemptionStatus.CANCELED,
            )
            return

        await self.twitch.update_redemption_status(
            self.broadcaster_id,
            self.desk_down_reward_id,
            redemption_id,
            CustomRewardRedemptionStatus.FULFILLED,
        )

    async def configure_twitch(self) -> None:
        """Configures connection to the twitch API and sets up event listeners."""

        LOG.info("configuring twitch authentication...")
        self.twitch = await Twitch(self.config.client_id, self.config.client_secret)
        assert self.twitch is not None
        await self.twitch.authenticate_app([])
        target_scope = common.get_target_scope(
            self.config.channel_points_enabled, self.config.bits_enabled
        )

        await self.twitch.set_user_authentication(
            self.config.auth_token, target_scope, self.config.refresh_token
        )
        broadcaster = await first(self.twitch.get_users(logins=[self.config.broadcaster_name]))
        assert broadcaster is not None
        self.broadcaster_id = broadcaster.id

        self.eventsub = EventSubWebsocket(self.twitch, callback_loop=asyncio.get_running_loop())
        assert self.eventsub is not None
        self.eventsub.start()

        if self.config.channel_points_enabled:
            LOG.info("checking channel points rewards...")
            assert self.config.desk_up_reward_name is not None
            assert self.config.desk_down_reward_name is not None
            assert self.broadcaster_id is not None
            self.desk_up_reward_id, self.desk_down_reward_id = await common.set_up_channel_points(
                self.twitch,
                self.broadcaster_id,
                self.config.desk_up_reward_name,
                self.config.desk_down_reward_name,
            )
            LOG.info("listening for channel points...")
            await self.eventsub.listen_channel_points_custom_reward_redemption_add(
                self.broadcaster_id, self.callback_channel_points
            )

        if self.config.bits_enabled:
            LOG.info("listening for bits...")
            await self.eventsub.listen_channel_cheer(self.broadcaster_id, self.callback_bits)

    async def run(self) -> None:
        """Run the desk controller until it is asked to stop, then shut it down.

        :raises FatalException: when the controller fails to start
        :raises asyncio.CancelledError: when cancelled other than by ``request_exit()``
        """
        self.main_task = asyncio.current_task()
        self.configure_signal_handlers()

        try:
            await self._start_and_run()
        except asyncio.CancelledError:
            if not self.exit_requested:
                raise
            # cancelled by request_exit(), so carry on and shut down
            assert self.main_task is not None
            self.main_task.uncancel()

        # Wait for the shutdown to finish before returning, otherwise asyncio.run() cancels it,
        # which leaves the EventSub thread running and the process unable to exit.
        await self.shutdown()

    async def _start_and_run(self) -> None:
        """Connect to everything, then run until the controller is stopped.

        :raises FatalException: when the controller fails to start
        """
        self.running = True
        if self.config.display_server_enabled:
            # connect to the display server
            LOG.info(
                "connecting to display server at http://%s...", self.config.display_server_address
            )
            try:
                self.sio_client.connect("http://" + self.config.display_server_address)
            except socketio.client.exceptions.SocketIOError as exp:
                LOG.error(
                    "failed to connect to display server at %s: %s",
                    self.config.display_server_address,
                    exp,
                )
                raise FatalException from exp

        # connect to the desk via bluetooth
        LOG.info("connecting to desk bluetooth controller at %s...", self.config.controller_mac)
        try:
            await self.client.connect()
            await self.initialise_desk_state()
        except (BleakError, OSError) as exp:
            LOG.error("failed to connect to desk via bluetooth: %s", exp)
            raise FatalException from exp

        try:
            # configure twitch api connectivity
            await self.configure_twitch()
        except TwitchAPIException as exp:
            LOG.error("failed to configure twitch api connectivity: %s", exp)
            raise FatalException from exp

        LOG.info("finished starting controller")
        while self.running:
            LOG.debug("controller is running")
            if self.config.display_server_enabled:
                if self.reconnect_display_server_required:
                    await self.reconnect_display_server()
                self.display_height()
            if self.reconnect_bluetooth_required:
                await self.reconnect_bluetooth()
            await asyncio.sleep(POLL_INTERVAL)
