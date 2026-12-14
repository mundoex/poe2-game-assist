import threading
from typing import Callable
from config import ScriptConfig


class GameLoop:
    """Runs the game logic on its own long-lived worker thread, separate from the UI.

    The thread is started once and then paused/resumed; it reads the config on every
    tick so changes (including check_screen_rate_ms) apply without a restart.
    """

    def __init__(self, config: ScriptConfig, tick_fn: Callable[[], None]):
        self._config = config
        self._tick_fn = tick_fn
        self._running = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._run, name="game-loop", daemon=True)
        config.subscribe(lambda _: self._wake.set())

    @property
    def running(self) -> bool:
        return self._running.is_set()

    def start_thread(self) -> None:
        self._thread.start()

    def resume(self) -> None:
        self._running.set()
        self._wake.set()
        print("started")

    def pause(self) -> None:
        self._running.clear()
        self._wake.set()
        print("paused")

    def toggle(self) -> None:
        if self.running:
            self.pause()
        else:
            self.resume()

    def _run(self) -> None:
        while True:
            self._running.wait()
            self._wake.clear()
            try:
                self._tick_fn()
            except Exception as e:
                print(f"game loop tick failed: {e}")
            # Sleep for the configured rate, but wake early on pause or config change.
            self._wake.wait(self._config.configData.check_screen_rate_ms / 1000)
