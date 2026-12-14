import os
import queue
import threading
import tkinter as tk
from tkinter import messagebox
from typing import Callable
import keyboard
import pystray
from PIL import Image, ImageDraw
from config import ScriptConfig
from game_loop import GameLoop
from PathOfExile2GameStateController import PathOfExile2GameStateController
from screen_types import Size, Vector2
from IConfigurable import IConfigurable

UI_QUEUE_POLL_MS = 50


class UI(IConfigurable):
    """Overlay, config editor, tray icon and hotkeys.

    Threads:
      - Tk (overlay + config editor) runs on the thread that calls `run()`, which should be the main thread.
        Tk is not thread-safe, so every other thread hands work to it through `call_on_ui_thread`.
      - The tray icon runs on its own thread.
      - Hotkey callbacks run on the `keyboard` library's thread.
      - The game logic runs on GameLoop's thread; the UI only pauses/resumes it.
    """

    def __init__(self, config: ScriptConfig, screen_size: Size, game_controller: PathOfExile2GameStateController, game_loop: GameLoop):
        self.game_controller = game_controller
        self.game_loop = game_loop
        self.is_running_text_pos = game_controller.poe2_positions.get_top_of_mana_bar()
        self.screen_w = screen_size[0]
        self.screen_h = screen_size[1]
        self._on_kill = lambda: os._exit(0)

        self._ui_queue: queue.Queue[Callable[[], None]] = queue.Queue()
        self._root: tk.Tk | None = None
        self._overlay_canvas: tk.Canvas | None = None
        self._editor: tk.Toplevel | None = None
        self._tray_icon: pystray.Icon | None = None

        self._hotkey_handles: list = []
        self._bound_hotkeys: tuple[str, str] | None = None

        self.configure(config)
        config.subscribe(self.configure)

    # ---------- config ----------

    def configure(self, config: ScriptConfig) -> None:
        self.config = config
        self._bind_hotkeys()
        if self._tray_icon is not None:
            self._tray_icon.update_menu()

    def _bind_hotkeys(self) -> None:
        cfg = self.config.configData
        wanted = (cfg.hotkey_toggle, cfg.hotkey_exit)
        if wanted == self._bound_hotkeys:
            return

        for handle in self._hotkey_handles:
            try:
                keyboard.remove_hotkey(handle)
            except (KeyError, ValueError):
                pass
        self._hotkey_handles = []

        try:
            self._hotkey_handles.append(keyboard.add_hotkey(cfg.hotkey_toggle, self.toggle))
            self._hotkey_handles.append(keyboard.add_hotkey(cfg.hotkey_exit, self.kill))
            self._bound_hotkeys = wanted
        except ValueError as e:
            self._bound_hotkeys = None
            print(f"invalid hotkey in config: {e}")

    # ---------- thread plumbing ----------

    def call_on_ui_thread(self, fn: Callable[[], None]) -> None:
        """Schedules fn to run on the Tk thread. Safe to call from any thread."""
        self._ui_queue.put(fn)

    def _drain_ui_queue(self) -> None:
        while True:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as e:
                print(f"ui task failed: {e}")
        self._root.after(UI_QUEUE_POLL_MS, self._drain_ui_queue)

    # ---------- run control ----------

    @property
    def running(self) -> bool:
        return self.game_loop.running

    def toggle(self) -> None:
        self.game_loop.toggle()
        if self._tray_icon is not None:
            self._tray_icon.update_menu()

    def kill(self) -> None:
        self.game_loop.pause()
        if self._tray_icon is not None:
            self._tray_icon.stop()
        if self._on_kill:
            self._on_kill()

    def show_error(self, title: str, message: str) -> None:
        def _show():
            messagebox.showerror(title, message, parent=self._editor or self._root)
        self.call_on_ui_thread(_show)

    # ---------- overlay ----------

    def _debug_points(self) -> list[Vector2]:
        health_pixels, energy_shield_pixels, poison_pixel, mana_pixel, rage_pixel = self.game_controller.reader.pixels_to_be_read
        return [*health_pixels, *energy_shield_pixels, poison_pixel, mana_pixel, rage_pixel]

    def _draw_debug_pixels(self, canvas: tk.Canvas, points: list[Vector2]) -> None:
        for x, y in points:
            canvas.create_rectangle(x, y + 1, x + 1, y + 2, fill="white", outline="white", tags="debug_px")

    def _build_overlay(self, root: tk.Tk) -> None:
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.geometry(f"{self.screen_w}x{self.screen_h}+0+0")
        root.configure(bg="black")

        if os.name == "nt":
            root.attributes("-transparentcolor", "black")
        else:
            root.attributes("-alpha", 0.4)

        canvas = tk.Canvas(root, width=self.screen_w, height=self.screen_h, bg="black", highlightthickness=0)
        canvas.pack()
        self._overlay_canvas = canvas

        status_text = canvas.create_text(self.is_running_text_pos[0], self.is_running_text_pos[1], text="Paused", fill="white", anchor="sw", font=("Arial", 10, "bold"))
        frame_text = canvas.create_text(self.screen_w - 10, 10, text="", fill="white", anchor="ne", font=("Arial", 10, "bold"))

        def _poll():
            cfg = self.config.configData
            canvas.delete("debug_px")
            if cfg.draw_script_state_overlay:
                canvas.itemconfig(status_text, text="Running" if self.running else "Paused")
                canvas.itemconfig(frame_text, text=f"frame: {self.game_controller.frame}" if cfg.debug else "")
                if cfg.debug:
                    self._draw_debug_pixels(canvas, self._debug_points())
            else:
                canvas.itemconfig(status_text, text="")
                canvas.itemconfig(frame_text, text="")
            root.after(cfg.check_screen_rate_ms, _poll)

        root.after(self.config.configData.check_screen_rate_ms, _poll)

    # ---------- config editor (Tk thread only) ----------

    def _open_config_editor(self) -> None:
        if self._editor is not None and self._editor.winfo_exists():
            self._editor.deiconify()
            self._editor.lift()
            self._editor.focus_force()
            return

        editor = tk.Toplevel(self._root)
        editor.title("Edit config.json")
        editor.attributes("-topmost", True)
        self._editor = editor

        text = tk.Text(editor, width=80, height=30, wrap="none")
        text.pack(fill="both", expand=True)
        text.insert("1.0", self.config.to_text())

        def close():
            self._editor = None
            editor.destroy()

        def save():
            try:
                # Validates first; on error nothing is written and the running config is untouched.
                self.config.apply_text(text.get("1.0", "end-1c"))
            except ValueError as e:
                messagebox.showerror("Invalid config", str(e), parent=editor)
                return
            close()

        button_frame = tk.Frame(editor)
        button_frame.pack(fill="x")
        tk.Button(button_frame, text="Save", command=save).pack(side="left")
        tk.Button(button_frame, text="Cancel", command=close).pack(side="left")
        editor.protocol("WM_DELETE_WINDOW", close)

    # ---------- tray (runs on its own thread) ----------

    def _create_tray_icon(self):
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        # bottle body
        draw.rounded_rectangle((14, 28, 50, 60), radius=6, fill=(30, 100, 220), outline=(10, 60, 160), width=2)
        # bottle neck
        draw.rectangle((24, 14, 40, 30), fill=(30, 100, 220), outline=(10, 60, 160), width=2)
        # bottle cap
        draw.rounded_rectangle((20, 8, 44, 18), radius=3, fill=(10, 60, 160))
        # shine highlight
        draw.ellipse((18, 34, 26, 48), fill=(100, 180, 255, 120))
        return img

    def _tray_toggle(self, icon, item):
        self.toggle()

    def _tray_edit_config(self, icon, item):
        self.call_on_ui_thread(self._open_config_editor)

    def _tray_stop(self, icon, item):
        self.kill()

    def _toggle_label(self, item):
        hotkey = self.config.configData.hotkey_toggle
        return f"Pause({hotkey})" if self.running else f"Start({hotkey})"

    def _exit_label(self, item):
        return f"Exit({self.config.configData.hotkey_exit})"

    def _run_tray(self) -> None:
        self._tray_icon = pystray.Icon(
            "poe2-mana",
            self._create_tray_icon(),
            "POE2 Mana Bot",
            menu=pystray.Menu(
                pystray.MenuItem(self._toggle_label, self._tray_toggle),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Edit Config", self._tray_edit_config),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(self._exit_label, self._tray_stop),
            ),
        )
        self._tray_icon.run()

    # ---------- entry point ----------

    def run(self) -> None:
        """Starts the tray thread and runs the Tk loop on the calling thread (blocks)."""
        root = tk.Tk()
        self._root = root
        self._build_overlay(root)

        threading.Thread(target=self._run_tray, name="tray", daemon=True).start()

        root.after(UI_QUEUE_POLL_MS, self._drain_ui_queue)
        root.mainloop()
