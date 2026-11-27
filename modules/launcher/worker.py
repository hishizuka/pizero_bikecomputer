"""Background worker for the Maintenance network paths.

Reads and ON/OFF switches run one at a time in a thread so that the buttons
stay live. The worker imports modules.launcher.network itself because that
import takes a few seconds (it loads the app's network helpers).
"""

import os
import queue
import threading


class NetworkWorker:
    """Results are queued; `fd` becomes readable when one is ready."""

    def __init__(self, settings):
        self._tasks = queue.Queue()
        self._results = queue.SimpleQueue()
        self.fd, self._wake_fd = os.pipe()
        threading.Thread(target=self._loop, args=(settings,), daemon=True).start()

    def submit(self, name=None):
        """Read all paths, after switching `name` when given."""
        self._tasks.put(name)

    def results(self):
        os.read(self.fd, 64)
        while True:
            try:
                yield self._results.get_nowait()
            except queue.Empty:
                return

    def close(self):
        self._tasks.shutdown(immediate=True)
        os.close(self.fd)

    def _loop(self, settings):
        paths = None
        try:
            while True:
                name = self._tasks.get()
                error = None
                try:
                    if paths is None:
                        from modules.launcher.network import NetworkPaths

                        paths = NetworkPaths(settings)
                    if name is not None:
                        error = paths.toggle(name)
                    rows = paths.read()
                except Exception as exc:  # Report failures without stopping the worker.
                    rows, error = None, error or str(exc)
                self._results.put((name, rows, error))
                os.write(self._wake_fd, b"x")
        except (queue.ShutDown, BrokenPipeError):
            pass
        finally:
            os.close(self._wake_fd)
