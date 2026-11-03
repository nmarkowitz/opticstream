from .cli import oct_cli
from . import deploy  # noqa: F401 - register oct deploy commands
from . import preview  # noqa: F401 - register oct preview command
from . import run  # noqa: F401 - register oct run command
from . import serve  # noqa: F401 - register oct serve commands
from . import setup  # noqa: F401 - register oct setup commands
from . import state  # noqa: F401 - register oct state commands
from . import watch  # noqa: F401 - register oct watch commands
from . import watch_enface  # noqa: F401 - register acquisition preview watcher

__all__ = ["oct_cli", "deploy", "preview", "run", "serve", "setup", "state", "watch"]
