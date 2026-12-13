import queue

import pytest

from pi_con.bluetooth import BluetoothSpeakers
from pi_con.events import EventBus
from pi_con.skills import best_match, load_skills

SALON, TV, KEYS = "AA:00:00:00:00:01", "AA:00:00:00:00:02", "AA:00:00:00:00:03"


class FakeTools:
    """bluetoothctl and pactl: `paired` and `nearby` devices; `sinks` are the ones PipeWire can play on."""

    def __init__(self, paired=(), nearby=(), playable=()):
        self.names = {SALON: "Salon", TV: "TV Voisin", KEYS: "Bluetooth Keyboard"}
        self.paired, self.nearby, self.playable = list(paired), list(nearby), set(playable)
        self.sinks: set[str] = set()
        self.commands: list[list[str]] = []

    def __call__(self, command, timeout=30.0):
        self.commands.append(command)
        if command[0] == "pactl":
            return "".join(f"1\tbluez_output.{a.replace(':', '_')}.1\tPipeWire\n" for a in self.sinks)
        if command[1] == "devices":
            found = self.paired if "Paired" in command else self.paired + self.nearby
            return "".join(f"Device {a} {self.names[a]}\n" for a in found)
        if command[1] == "info":
            return "Icon: input-keyboard" if command[2] == KEYS else "Icon: audio-card"
        if command[1] == "connect" and command[2] in self.playable:
            self.sinks.add(command[2])
        if command[1] == "--agent":
            self.paired.append(command[-1])
        return ""


def say(tools, mode, heard=""):
    bus = EventBus()
    live, _ = bus.subscribe()
    BluetoothSpeakers(bus, tools).request(mode, heard)
    try:
        return live.get(timeout=5)["text"]
    except queue.Empty:
        pytest.fail("no answer")


def test_linked_without_an_audio_output_is_not_connected():
    tools = FakeTools(paired=[KEYS, SALON])
    status = BluetoothSpeakers(EventBus(), tools).status()
    assert (status["connected"], status["paired"]) == (None, "Salon")
    assert "Je n'arrive pas" in say(tools, "connect")


def test_connect_makes_the_speaker_the_default_output():
    tools = FakeTools(paired=[SALON], playable=[SALON])
    assert say(tools, "connect") == "L'enceinte Salon est connectée."
    assert ["pactl", "set-default-sink", "bluez_output.AA_00_00_00_00_01.1"] in tools.commands


def test_pairing_never_guesses_between_two_new_speakers():
    tools = FakeTools(nearby=[SALON, TV, KEYS], playable=[SALON])
    assert "plusieurs" in say(tools, "pair", "appaire une enceinte")
    assert not tools.paired
    assert say(tools, "pair", "appaire avec salon") == "L'enceinte Salon est appairée et connectée."


@pytest.mark.parametrize("heard, mode", [
    ("connecte l'enceinte", "connect"),
    ("connecte toi à salon", "connect"),
    ("déconnecte l'enceinte", "disconnect"),
    ("appaire une enceinte", "pair"),
    ("est-ce que l'enceinte est connectée", "status"),
])
def test_spoken_sentences_pick_the_right_bluetooth_action(heard, mode):
    match = best_match(heard, load_skills("config/skills.json"), 0.8)
    assert match is not None and match.skill.action == {"type": "bluetooth", "mode": mode}
