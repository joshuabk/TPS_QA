"""Runs the TPS QA app as a network server (production use), with the Waitress web server.

    python serve.py            listens on every network address of this computer, port 2010
    python serve.py 8080       another port

The port can also be set with the environment variable TPSQA_PORT, and the address with TPSQA_BIND
(for example 127.0.0.1 to allow this computer only). Use "Start TPS QA server.bat" on Windows.
"""
import os
import socket
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
os.environ.setdefault("TPSQA_SERVER", "1")


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("TPSQA_PORT", "2010"))
    bind = os.environ.get("TPSQA_BIND", "0.0.0.0")
    try:
        from waitress import serve
    except ImportError:
        sys.exit("The 'waitress' package is not installed. Run:  python -m pip install -r requirements.txt")
    from config.wsgi import application
    name = socket.gethostname()
    print(f"TPS QA is running on port {port}.")
    print(f"Open it from another computer at  http://{name}:{port}/  (or this computer's IP address).")
    print("Leave this window open; close it to stop the app.")
    # one process (the import runs in a background thread of this process); several threads for page requests
    serve(application, host=bind, port=port, threads=8, channel_timeout=1800)


if __name__ == "__main__":
    main()
