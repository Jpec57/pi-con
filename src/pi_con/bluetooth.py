"""Bluetooth speaker: its state for the UI, and connect / disconnect / pair on request (BlueZ and PipeWire command line tools).

"Connected" means PipeWire has an audio output for it: BlueZ alone also says yes for a link that cannot play anything.
"""
from __future__ import annotations

import logging
import subprocess
import threading

from .events import EventBus
from .skills import normalize

logger = logging.getLogger(__name__)

SCAN_SECONDS = 15


def _run(command: list[str], timeout: float = 30.0) -> str:
    """Output of a command, or "" if it cannot run (no Bluetooth tools on the Mac)."""
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired) as error:
        logger.debug("%s: %s", command[0], error)
        return ""


class BluetoothSpeakers:
    def __init__(self, bus: EventBus, run=_run) -> None:
        self.bus = bus
        self.run = run
        self._busy = threading.Lock()  # one connect or scan at a time

    def _devices(self, *which: str) -> list[tuple[str, str]]:
        """(address, name) pairs from `bluetoothctl devices [Paired]`."""
        lines = self.run(["bluetoothctl", "devices", *which]).splitlines()
        return [(parts[1], parts[2]) for parts in (line.split(" ", 2) for line in lines) if len(parts) == 3 and parts[0] == "Device"]

    def _is_audio(self, address: str) -> bool:
        info = self.run(["bluetoothctl", "info", address])
        return "0000110b-" in info or "Icon: audio-" in info  # 110b = audio sink

    def _speakers(self) -> list[tuple[str, str]]:
        return [device for device in self._devices("Paired") if self._is_audio(device[0])]

    def _sink(self, address: str) -> str:
        key = "bluez_output." + address.replace(":", "_")
        return next((line.split()[1] for line in self.run(["pactl", "list", "short", "sinks"]).splitlines() if key in line), "")

    def status(self) -> dict:
        speakers = self._speakers()
        connected = next((name for address, name in speakers if self._sink(address)), None)
        available = bool(speakers) or "Controller" in self.run(["bluetoothctl", "show"])
        return {"available": available, "connected": connected, "paired": speakers[0][1] if speakers else None, "busy": self._busy.locked()}

    def request(self, mode: str, heard: str = "") -> str:
        """Start `mode` (status, connect, disconnect, pair) in the background; the result is said when it is known."""
        if not self._busy.acquire(blocking=False):
            return "Je m'occupe déjà du Bluetooth, un instant."

        def work() -> None:
            try:
                message = getattr(self, "_" + mode)(set(normalize(heard)))
            except Exception:
                logger.exception("Bluetooth %s failed", mode)
                message = "Le Bluetooth a rencontré une erreur."
            finally:
                self._busy.release()
            self.bus.publish("ai_reply", text=message, provider="local", end=True)

        threading.Thread(target=work, name="bluetooth", daemon=True).start()
        return {
            "status": "Je vérifie l'enceinte.",
            "connect": "Je connecte l'enceinte.",
            "disconnect": "Je déconnecte l'enceinte.",
            "pair": "Je cherche une enceinte. Mets-la en mode appairage.",
        }[mode]

    @staticmethod
    def _named(devices: list[tuple[str, str]], words: set[str]) -> list[tuple[str, str]]:
        """The devices whose name was said, or all of them if none was."""
        said = [device for device in devices if normalize(device[1]) and set(normalize(device[1])) <= words]
        return said or devices

    def _status(self, words: set[str]) -> str:
        status = self.status()
        if status["connected"]:
            return f"L'enceinte {status['connected']} est connectée."
        if status["paired"]:
            return f"L'enceinte {status['paired']} est appairée mais pas connectée."
        return "Aucune enceinte Bluetooth n'est appairée."

    def _connect(self, words: set[str]) -> str:
        speakers = self._named(self._speakers(), words)
        if not speakers:
            return "Aucune enceinte n'est appairée. Dis : appaire une enceinte."
        for address, name in speakers:
            if self._link(address):
                return f"L'enceinte {name} est connectée."
        return f"Je n'arrive pas à connecter l'enceinte {speakers[0][1]}. Vérifie qu'elle est allumée et libre."

    def _link(self, address: str) -> bool:
        if not self._sink(address):
            self.run(["bluetoothctl", "connect", address])
            for _ in range(10):  # the audio output appears a few seconds after the link
                if self._sink(address):
                    break
                self.run(["sleep", "1"])
        sink = self._sink(address)
        if sink:
            self.run(["bluetoothctl", "trust", address])  # lets it reconnect by itself when switched on
            self.run(["pactl", "set-default-sink", sink])
        return bool(sink)

    def _disconnect(self, words: set[str]) -> str:
        connected = [device for device in self._speakers() if self._sink(device[0])]
        if not connected:
            return "Aucune enceinte n'est connectée."
        address, name = self._named(connected, words)[0]
        self.run(["bluetoothctl", "disconnect", address])
        return f"L'enceinte {name} est déconnectée."

    def _pair(self, words: set[str]) -> str:
        known = {address for address, _ in self._devices("Paired")}
        self.run(["bluetoothctl", "--timeout", str(SCAN_SECONDS), "scan", "on"], SCAN_SECONDS + 10)
        found = self._named([d for d in self._devices() if d[0] not in known and self._is_audio(d[0])], words)
        if not found:
            return "Je n'ai trouvé aucune nouvelle enceinte."
        if len(found) > 1:  # never guess: a neighbour's TV is also an audio device
            return f"J'en ai trouvé plusieurs : {', '.join(name for _, name in found)}. Redis appaire suivi du nom."
        address, name = found[0]
        self.run(["bluetoothctl", "--agent", "NoInputNoOutput", "pair", address])
        if address not in {a for a, _ in self._devices("Paired")}:
            return f"L'appairage avec {name} a échoué."
        return f"L'enceinte {name} est appairée et connectée." if self._link(address) else f"{name} est appairée, mais je n'arrive pas à la connecter."
