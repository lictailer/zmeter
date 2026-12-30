"""Qt adapter of the artificial channel (phase 2 PR 14, ADR 003).

The logic is ``zcore.channels.artificial.ArtificialChannelPair``. This object
re-emits the events of the session's pair as the Qt signals its page connects
to.
Everything else (names, limits, equations, ``set_channel_value`` and so on) is
the pair's own. Removed with the phase 3 scan window split.
"""

from PyQt6 import QtCore

from zcore.channels.artificial import (
    ArtificialCenterChanged,
    ArtificialChannelPair,
    ArtificialStateChanged,
    ArtificialTargetChanged,
)
from zcore.events import LogEntry


class ArtificialChannelLogic(QtCore.QObject):
    sig_state_changed = QtCore.pyqtSignal(object)
    sig_target_changed = QtCore.pyqtSignal(object)
    sig_center_changed = QtCore.pyqtSignal(object)
    sig_log = QtCore.pyqtSignal(str, str)

    def __init__(self, pair: ArtificialChannelPair, parent=None):
        super().__init__(parent)
        self.pair = pair
        self.pair.events.subscribe(self._forward_event)

    def _forward_event(self, event):
        if isinstance(event, ArtificialStateChanged):
            self.sig_state_changed.emit(event.state)
        elif isinstance(event, ArtificialTargetChanged):
            self.sig_target_changed.emit(event.target)
        elif isinstance(event, ArtificialCenterChanged):
            self.sig_center_changed.emit(event.center)
        elif isinstance(event, LogEntry):
            self.sig_log.emit(event.level.upper(), event.message)

    @property
    def RAMP_INTER_STEP_DELAY_S(self):
        return self.pair.RAMP_INTER_STEP_DELAY_S

    @RAMP_INTER_STEP_DELAY_S.setter
    def RAMP_INTER_STEP_DELAY_S(self, seconds):
        self.pair.RAMP_INTER_STEP_DELAY_S = seconds

    def __getattr__(self, name):
        # Only names this object does not have itself end up here.
        if name == "pair":  # not built yet
            raise AttributeError(name)
        return getattr(self.pair, name)
