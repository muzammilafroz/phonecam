"""``python -m phonecam [--minimized] [--no-tray] [--port N] [--selftest] [--write-icon PATH]``"""

from .app import run_and_exit

if __name__ == "__main__":
    run_and_exit()
