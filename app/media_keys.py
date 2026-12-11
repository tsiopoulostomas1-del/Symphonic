import ctypes
import logging
import os
import sys
from ctypes import wintypes

from PySide6.QtCore import QAbstractNativeEventFilter


logger = logging.getLogger(__name__)

WM_HOTKEY = 0x0312
MOD_NOREPEAT = 0x4000
VK_MEDIA_PLAY_PAUSE = 0xB3
VK_MEDIA_PAUSE = 0xF2
VK_MEDIA_PLAY = 0xFA
VK_VOLUME_MUTE = 0xAD


class _HotkeyMessage(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_ssize_t),
        ("time", wintypes.DWORD),
        ("x", wintypes.LONG),
        ("y", wintypes.LONG),
    ]


class WindowsMediaKeys(QAbstractNativeEventFilter):
    def __init__(self, player, toggle_mute):
        super().__init__()
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.RegisterHotKey.argtypes = [
            wintypes.HWND, wintypes.INT, wintypes.UINT, wintypes.UINT,
        ]
        self._user32.RegisterHotKey.restype = wintypes.BOOL
        self._user32.UnregisterHotKey.argtypes = [wintypes.HWND, wintypes.INT]
        self._user32.UnregisterHotKey.restype = wintypes.BOOL
        self._callbacks = {
            1: (VK_MEDIA_PLAY_PAUSE, player.toggle_play_pause),
            2: (VK_MEDIA_PLAY, player.play),
            3: (VK_MEDIA_PAUSE, player.pause),
            4: (VK_VOLUME_MUTE, toggle_mute),
        }
        self._registered = []

    def start(self):
        for hotkey_id, (virtual_key, _) in self._callbacks.items():
            if self._user32.RegisterHotKey(
                None, hotkey_id, MOD_NOREPEAT, virtual_key
            ):
                self._registered.append(hotkey_id)
            else:
                logger.warning(
                    "Could not register global media key %#x (Windows error %s).",
                    virtual_key,
                    ctypes.get_last_error(),
                )

    def nativeEventFilter(self, event_type, message):
        if bytes(event_type) not in (
            b"windows_generic_MSG",
            b"windows_dispatcher_MSG",
        ):
            return False
        native_message = ctypes.cast(
            int(message), ctypes.POINTER(_HotkeyMessage)
        ).contents
        if native_message.message != WM_HOTKEY:
            return False
        callback = self._callbacks.get(native_message.wParam)
        if not callback:
            return False
        callback[1]()
        return True

    def close(self):
        for hotkey_id in self._registered:
            self._user32.UnregisterHotKey(None, hotkey_id)
        self._registered.clear()


if sys.platform.startswith("linux"):
    from PySide6.QtDBus import (
        QDBusConnection,
        QDBusMessage,
        QDBusObjectPath,
        QDBusVariant,
        QDBusVirtualObject,
    )

    class LinuxMprisService(QDBusVirtualObject):
        SERVICE = "org.mpris.MediaPlayer2.symphonic"
        PATH = "/org/mpris/MediaPlayer2"
        ROOT_INTERFACE = "org.mpris.MediaPlayer2"
        PLAYER_INTERFACE = "org.mpris.MediaPlayer2.Player"
        PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"

        _INTROSPECTION = """<node>
  <interface name="org.mpris.MediaPlayer2">
    <method name="Raise"/>
    <method name="Quit"/>
    <property name="CanQuit" type="b" access="read"/>
    <property name="CanRaise" type="b" access="read"/>
    <property name="HasTrackList" type="b" access="read"/>
    <property name="Identity" type="s" access="read"/>
    <property name="DesktopEntry" type="s" access="read"/>
    <property name="SupportedUriSchemes" type="as" access="read"/>
    <property name="SupportedMimeTypes" type="as" access="read"/>
  </interface>
  <interface name="org.mpris.MediaPlayer2.Player">
    <method name="Next"/>
    <method name="Previous"/>
    <method name="Pause"/>
    <method name="PlayPause"/>
    <method name="Stop"/>
    <method name="Play"/>
    <property name="PlaybackStatus" type="s" access="read"/>
    <property name="LoopStatus" type="s" access="read"/>
    <property name="Rate" type="d" access="read"/>
    <property name="Shuffle" type="b" access="read"/>
    <property name="Metadata" type="a{sv}" access="read"/>
    <property name="Volume" type="d" access="read"/>
    <property name="Position" type="x" access="read"/>
    <property name="MinimumRate" type="d" access="read"/>
    <property name="MaximumRate" type="d" access="read"/>
    <property name="CanGoNext" type="b" access="read"/>
    <property name="CanGoPrevious" type="b" access="read"/>
    <property name="CanPlay" type="b" access="read"/>
    <property name="CanPause" type="b" access="read"/>
    <property name="CanSeek" type="b" access="read"/>
    <property name="CanControl" type="b" access="read"/>
  </interface>
  <interface name="org.freedesktop.DBus.Properties">
    <method name="Get">
      <arg name="interface_name" type="s" direction="in"/>
      <arg name="property_name" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="GetAll">
      <arg name="interface_name" type="s" direction="in"/>
      <arg name="properties" type="a{sv}" direction="out"/>
    </method>
    <signal name="PropertiesChanged">
      <arg name="interface_name" type="s"/>
      <arg name="changed_properties" type="a{sv}"/>
      <arg name="invalidated_properties" type="as"/>
    </signal>
  </interface>
</node>"""

        def __init__(self, window, player):
            super().__init__()
            self.window = window
            self.player = player
            self.connection = QDBusConnection.sessionBus()
            self._registered = False

        def start(self):
            if not self.connection.isConnected():
                logger.info("MPRIS unavailable: no Linux session bus.")
                return False
            if not self.connection.registerService(self.SERVICE):
                logger.warning("Could not register the Symphonic MPRIS service.")
                return False
            if not self.connection.registerVirtualObject(self.PATH, self):
                self.connection.unregisterService(self.SERVICE)
                logger.warning("Could not register the Symphonic MPRIS object.")
                return False

            self._registered = True
            self.player.playback_state_changed.connect(
                self._playback_state_changed
            )
            self.player.track_changed.connect(self._track_changed)
            return True

        def introspect(self, _path):
            return self._INTROSPECTION

        def handleMessage(self, message, connection):
            interface = message.interface()
            member = message.member()
            if interface == self.PROPERTIES_INTERFACE:
                return self._handle_properties(message, connection, member)
            if interface == self.ROOT_INTERFACE:
                if member == "Raise":
                    self.window.showNormal()
                    self.window.raise_()
                    self.window.activateWindow()
                elif member == "Quit":
                    self.window.close()
                else:
                    return False
                connection.send(message.createReply())
                return True
            if interface != self.PLAYER_INTERFACE:
                return False

            callbacks = {
                "Next": self.player.next,
                "Previous": self.player.prev,
                "Pause": self.player.pause,
                "PlayPause": self.player.toggle_play_pause,
                "Stop": self.player.media_player.stop,
                "Play": self.player.play,
            }
            callback = callbacks.get(member)
            if callback is None:
                return False
            callback()
            connection.send(message.createReply())
            return True

        def _handle_properties(self, message, connection, member):
            arguments = message.arguments()
            if member == "Get" and len(arguments) == 2:
                properties = self._properties(arguments[0])
                if arguments[1] not in properties:
                    return False
                reply = message.createReply(
                    [QDBusVariant(properties[arguments[1]])]
                )
            elif member == "GetAll" and len(arguments) == 1:
                properties = self._properties(arguments[0])
                if properties is None:
                    return False
                reply = message.createReply(
                    [{
                        name: QDBusVariant(value)
                        for name, value in properties.items()
                    }]
                )
            else:
                return False
            connection.send(reply)
            return True

        def _properties(self, interface):
            if interface == self.ROOT_INTERFACE:
                return {
                    "CanQuit": True,
                    "CanRaise": True,
                    "HasTrackList": False,
                    "Identity": "Symphonic",
                    "DesktopEntry": "symphonic",
                    "SupportedUriSchemes": ["http", "https"],
                    "SupportedMimeTypes": ["audio/mpeg", "audio/flac"],
                }
            if interface != self.PLAYER_INTERFACE:
                return None

            state = self.player.media_player.playbackState()
            if state == self.player.media_player.PlayingState:
                playback_status = "Playing"
            elif state == self.player.media_player.PausedState:
                playback_status = "Paused"
            else:
                playback_status = "Stopped"
            metadata = {
                "mpris:trackid": QDBusObjectPath(
                    "/org/mpris/MediaPlayer2/track/current"
                )
            }
            if 0 <= self.player.current_index < len(self.player.queue):
                song = self.player.queue[self.player.current_index]["song_data"]
                title = song.get("title")
                artist = song.get("artist")
                album = song.get("album")
                if title:
                    metadata["xesam:title"] = str(title)
                if isinstance(artist, str) and artist:
                    metadata["xesam:artist"] = [artist]
                if album:
                    metadata["xesam:album"] = str(album)
                if song.get("duration"):
                    metadata["mpris:length"] = int(song["duration"]) * 1000000
            return {
                "PlaybackStatus": playback_status,
                "LoopStatus": "Playlist" if self.player.is_repeat else "None",
                "Rate": 1.0,
                "Shuffle": self.player.is_shuffle,
                "Metadata": metadata,
                "Volume": self.window.volume_slider.value() / 100.0,
                "Position": self.player.media_player.position() * 1000,
                "MinimumRate": 1.0,
                "MaximumRate": 1.0,
                "CanGoNext": bool(self.player.queue),
                "CanGoPrevious": bool(self.player.queue),
                "CanPlay": bool(self.player.queue),
                "CanPause": bool(self.player.queue),
                "CanSeek": self.player.media_player.duration() > 0,
                "CanControl": True,
            }

        def _playback_state_changed(self, _state):
            self._emit_properties_changed(["PlaybackStatus"])

        def _track_changed(self, _song):
            self._emit_properties_changed(["Metadata"])

        def _emit_properties_changed(self, names):
            if not self._registered:
                return
            properties = self._properties(self.PLAYER_INTERFACE)
            message = QDBusMessage.createSignal(
                self.PATH,
                self.PROPERTIES_INTERFACE,
                "PropertiesChanged",
            )
            message.setArguments([
                self.PLAYER_INTERFACE,
                {
                    name: QDBusVariant(properties[name])
                    for name in names
                },
                [],
            ])
            self.connection.send(message)

        def close(self):
            if self._registered:
                self.connection.unregisterObject(self.PATH)
                self.connection.unregisterService(self.SERVICE)
                self._registered = False


def create_media_key_controller(window, player):
    if os.name == "nt":
        return WindowsMediaKeys(player, window.toggle_mute)
    if sys.platform.startswith("linux"):
        return LinuxMprisService(window, player)
    return None
