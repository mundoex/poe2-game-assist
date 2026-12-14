import json
import os
import sys
import threading
import time
from typing import Callable
from dataclasses import asdict, dataclass, field, fields, is_dataclass

def get_default_config_path_windows() -> str:
    base_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_dir, "config.json")

def get_default_config_path_linux() -> str:
    raise NotImplementedError("Default config path for Linux is not implemented. Please specify the config path manually.")

@dataclass
class ThresholdActionConfig:
    press_health_potion: bool = False
    press_mana_potion: bool = False
    press_ability_1: bool = False
    press_ability_2: bool = False
    press_ability_3: bool = False
    press_ability_4: bool = False
    press_escape_key: bool = False
    cooldown_rate_ms: int = 10000

@dataclass
class ScriptConfigData:
    check_screen_rate_ms: int = 500
    double_check_if_playing: bool = False

    hp_threshold_percent: int = 50
    mana_threshold_percent: int = 50
    rage_threshold_percent: int = 0
    energy_shield_below_bars: int = 1
    energy_shield_percent: int = 0
    chaos_inoculation: bool = False
    health_reservation_percent: int = 0
    has_runic_ward: bool = False

    health_potion_key: str = "1"
    mana_potion_key: str = "2"
    ability_1_key: str = "Q"
    ability_2_key: str = "W"
    ability_3_key: str = "E"
    ability_4_key: str = "R"

    hotkey_toggle: str = "F7"
    hotkey_exit: str = "F9"

    on_health_below_threshold: ThresholdActionConfig = field(default_factory=ThresholdActionConfig)
    on_mana_below_threshold: ThresholdActionConfig = field(default_factory=ThresholdActionConfig)
    on_rage_below_threshold: ThresholdActionConfig = field(default_factory=ThresholdActionConfig)
    on_energy_shield_below_threshold: ThresholdActionConfig = field(default_factory=ThresholdActionConfig)
    on_poison: ThresholdActionConfig = field(default_factory=ThresholdActionConfig)
    on_shocked: ThresholdActionConfig = field(default_factory=ThresholdActionConfig)
    on_repeat: ThresholdActionConfig = field(default_factory=ThresholdActionConfig)

    debug: bool = False
    draw_script_state_overlay: bool = True

def _apply_config_data(instance, data: dict) -> None:
    for f in fields(instance):
        if f.name not in data:
            continue

        value = data[f.name]
        if is_dataclass(f.type) and isinstance(value, dict):
            _apply_config_data(getattr(instance, f.name), value)
        elif isinstance(value, f.type):
            setattr(instance, f.name, value)

ConfigListener = Callable[["ScriptConfig"], None]

class ScriptConfig:
    """Holds the current ScriptConfigData.

    `configData` is always replaced as a whole (never mutated in place), so a thread
    that reads it once gets a consistent snapshot. Listeners registered with
    `subscribe` are called after every successful (re)load, on the thread that did it.
    """

    def __init__(self, path: str):
        self.path = path
        self.configData: ScriptConfigData = ScriptConfigData()
        self._lock = threading.RLock()
        self._listeners: list[ConfigListener] = []
        self._last_mtime: float | None = None

    @staticmethod
    def get_default_config_path() -> str:
        if os.name == "nt":
            return get_default_config_path_windows()
        else:
            return get_default_config_path_linux()

    @staticmethod
    def parse(text: str) -> ScriptConfigData:
        """Parses config JSON into a new ScriptConfigData. Raises ValueError on invalid input."""
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON: {e}") from e
        if not isinstance(data, dict):
            raise ValueError("Config must be a JSON object")

        config_data = ScriptConfigData()
        _apply_config_data(config_data, data)
        return config_data

    def subscribe(self, listener: ConfigListener) -> None:
        self._listeners.append(listener)

    def _set_data(self, config_data: ScriptConfigData) -> None:
        self.configData = config_data
        for listener in list(self._listeners):
            try:
                listener(self)
            except Exception as e:
                print(f"config listener {listener!r} failed: {e}")

    def _file_mtime(self) -> float | None:
        try:
            return os.path.getmtime(self.path)
        except OSError:
            return None

    def load(self) -> None:
        """(Re)loads the config file. If the file is missing it is created with defaults.
        If it is invalid, the current config is kept and ValueError is raised."""
        with self._lock:
            if not os.path.exists(self.path):
                self.save()
                self._set_data(self.configData)
                return

            with open(self.path) as f:
                text = f.read()
            self._last_mtime = self._file_mtime()
            self._set_data(self.parse(text))

    def apply_text(self, text: str) -> None:
        """Validates text, writes it to disk and makes it the running config.
        Raises ValueError (and changes nothing) if the text is invalid."""
        with self._lock:
            config_data = self.parse(text)
            self.write_text(text)
            self._set_data(config_data)

    def reload_if_changed(self) -> bool:
        """Reloads when the file changed on disk since the last load/save. Returns True if reloaded."""
        with self._lock:
            mtime = self._file_mtime()
            if mtime is None or mtime == self._last_mtime:
                return False
            try:
                self.load()
            except ValueError as e:
                # Don't retry the same broken file every poll; wait for the next change.
                self._last_mtime = mtime
                print(f"config file changed but is invalid, keeping current config: {e}")
                return False
            print("config reloaded from disk")
            return True

    def start_watching(self, interval_s: float = 1.0) -> threading.Thread:
        """Starts a daemon thread that picks up edits made to the config file while running."""
        def watch():
            while True:
                time.sleep(interval_s)
                self.reload_if_changed()

        thread = threading.Thread(target=watch, name="config-watcher", daemon=True)
        thread.start()
        return thread

    def write_text(self, text: str) -> None:
        with self._lock:
            with open(self.path, "w") as f:
                f.write(text)
            self._last_mtime = self._file_mtime()

    def to_text(self) -> str:
        return json.dumps(asdict(self.configData), indent=2)

    def save(self) -> None:
        self.write_text(self.to_text())
