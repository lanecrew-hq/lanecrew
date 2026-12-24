"""The one exception commands raise on purpose, and the exit codes sessions act on."""

FAILED = 1  # the work itself failed: a red gate, a failed command
REFUSED = 2  # the command was refused; the message says what to do first
NOT_YOURS = 3  # another session holds this lane now: stop
NOTHING_YET = 75  # a wait with --for ran out: start it again


class LaneError(Exception):
    """A refusal or a failure, with a message meant for whoever ran the command."""

    def __init__(self, message: str, code: int = REFUSED):
        super().__init__(message)
        self.code = code
