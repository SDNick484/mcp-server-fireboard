"""``python -m fireboard_mcp``: the same command line as the ``mcp-server-fireboard`` script.

A console script's first line holds the path of the interpreter it was installed with, so it stops
working when its venv is moved; ``-m`` only needs the interpreter it is run with.
"""

from .cli import main

main()
