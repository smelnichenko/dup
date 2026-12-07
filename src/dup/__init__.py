"""Find duplicate directory trees. Report only: nothing is ever changed."""

__version__ = "0.1.0"


class DupError(Exception):
    """An error to show the user as a one-line message, without a traceback."""
