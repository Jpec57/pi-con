import json
from datetime import datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import urlopen

import pytest

from pi_con.ai.conversation import AiAssistant
from pi_con.events import EventBus
from pi_con.memory import CONTEXT_CHARS, Memory
from pi_con.skills import Skill, best_match, load_skills
from pi_con.tools import build_tools
from pi_con.ui import start_ui

SKILLS = Path(__file__).parents[1] / "config" / "skills.json"


class Clock:
    def __init__(self):
        self.value = datetime(2026, 12, 13, 14, 30)

    def __call__(self):
        self.value += timedelta(seconds=1)
        return self.value


@pytest.fixture
def memory(tmp_path):
    return Memory(tmp_path / "memory", now=Clock())


def test_events_are_logged_per_day(memory):
    for event in (
        {"type": "transcript", "text": "allume la lumière"},
        {"type": "status", "message": "✓ Lumière"},
        {"type": "status", "message": "listening"},
        {"type": "say", "text": "C'est fait."},
        {"type": "score", "value": 0.2},
    ):
        memory.record(event)
    day = memory.read("2026-12-13")
    assert "## 14:30:" in day and "**Moi** : allume la lumière" in day
    assert "**Action** : Lumière" in day and "**Jarvis** : C'est fait." in day
    assert "listening" not in day
    assert "[[2026-12-13]]" in (memory.root / "Accueil.md").read_text(encoding="utf-8")


def test_update_keeps_history_and_source(memory):
    memory.log("Moi", "les volets sont des Shelly")
    memory.save("souvenir", "Volets du salon", "Marque Somfy.")
    saved = memory.save("souvenir", "volets du salon", "Marque Shelly.", status="vérifié")
    assert saved == "Souvenirs/Volets du salon"
    note = memory.read("Volets du salon")
    current, history = note.split("## Historique")
    assert "Marque Shelly." in current and "Somfy" in history
    assert "statut: vérifié" in note and 'source: "[[2026-12-13#' in note


def test_tasks_persist_across_restart_and_close(memory):
    memory.save("tâche", "Installer le robot", "Monter les roues.", state="suspendue", next_action="commander les moteurs")
    reopened = Memory(memory.root, now=memory.now)
    assert "(suspendue) commander les moteurs" in reopened.context("bonjour")
    reopened.save("tâche", "Installer le robot", "", state="terminée")
    assert "Installer le robot" not in reopened.context("bonjour")
    assert "Monter les roues." in reopened.read("Installer le robot")


def test_context_recalls_without_the_current_sentence(memory):
    memory.log("Moi", "je préfère le café sans sucre")
    memory.log("Jarvis", "C'est noté.")
    memory.log("Moi", "tu sais comment je bois mon café ?")
    recalled = memory.context("tu sais comment je bois mon café ?", resume=True)
    assert "sans sucre" in recalled and "comment je bois" not in recalled
    for number in range(40):
        memory.save("connaissance", f"Café {number}", "café " * 100)
    assert len(memory.context("café")) <= CONTEXT_CHARS


def test_search_prefers_title_and_ignores_accents(memory):
    memory.save("connaissance", "Divers", "une télévision dans la chambre")
    memory.save("souvenir", "Télévision du salon", "Elle est grande.")
    assert memory.search("television").index("Télévision du salon") < memory.search("television").index("Divers")
    assert memory.search("de la les") == "nothing found in memory"


def test_names_cannot_leave_the_vault(memory, tmp_path):
    (tmp_path / "secret.md").write_text("secret", encoding="utf-8")
    for name in ("../secret", str(tmp_path / "secret"), "secret"):
        with pytest.raises(ValueError):
            memory.read(name)
    assert memory.save("souvenir", "../../évasion", "x") == "Souvenirs/évasion"
    assert not (tmp_path / "évasion.md").exists()
    with pytest.raises(ValueError):
        memory.save("souvenir", "..", "x")
    with pytest.raises(ValueError):
        memory.save("autre", "a", "x")


def test_forget_moves_to_trash(memory):
    memory.save("souvenir", "Code du portail", "vieux")
    assert memory.forget("code du portail") == "Souvenirs/Code du portail"
    assert (memory.root / ".trash" / "Souvenirs" / "Code du portail.md").exists()
    assert "vieux" not in memory.search("portail")
    memory.log("Moi", "bonjour")
    with pytest.raises(ValueError):
        memory.forget("2026-12-13")


def test_hand_added_frontmatter_is_kept(memory):
    note = memory.root / "Projets" / "Robot.md"
    note.write_text("---\ntype: projet\ntags:\n  - maison\n---\n\nÀ la main.\n", encoding="utf-8")
    memory.save("projet", "Robot", "Nouveau.")
    text = note.read_text(encoding="utf-8")
    assert "tags:\n  - maison" in text and "À la main." in text.split("## Historique")[1]


def test_skill_catalogue_leaves_manual_notes(memory):
    action = {"type": "camera_hide"}
    memory.save("compétence", "Piloter les volets", "Script maison.")
    memory.sync_skills((Skill("Fermer", ("ferme",), action), Skill("Piloter les volets", ("volets",), action)))
    assert "- ferme" in memory.read("Fermer")
    assert "Script maison." in memory.read("Piloter les volets")
    memory.sync_skills((Skill("Ouvrir", ("ouvre",), action),))
    assert not (memory.root / "Compétences" / "Fermer.md").exists()
    assert (memory.root / "Compétences" / "Piloter les volets.md").exists()


class Router:
    bus = EventBus()


def test_memory_tools_are_for_the_local_assistant_only(memory):
    ai = {tool.name: tool for tool in build_tools(Router(), {}, None, lambda: (), "ai", memory)}
    assert ai["memory_save"].handler({"type": "souvenir", "title": "Chat", "content": "Il s'appelle Tom."}) == "saved in Souvenirs/Chat"
    assert "Tom" in ai["memory_search"].handler({"query": "chat"})
    mcp = {tool.name for tool in build_tools(Router(), {}, None, lambda: (), "mcp", memory)}
    assert not any(name.startswith("memory_") for name in mcp)


class State:
    provider = "openai"
    settings: dict = {}

    def fingerprint(self, name):
        return ()


class Provider:
    def run(self, system, past, text, tools, execute, on_text):
        self.system = system
        return "ok"


def test_assistant_recalls_and_survives_a_broken_memory(memory):
    memory.save("souvenir", "Chat", "Le chat s'appelle Tom.")
    provider = Provider()
    assistant = AiAssistant(EventBus(), State(), lambda: [], provider_factory=lambda name: provider, memory=memory)
    assert assistant.ask("comment s'appelle le chat ?") == "ok"
    assert "Tom" in provider.system
    memory.context = lambda *a, **k: 1 / 0
    assert assistant.ask("et le chat ?") == "ok"


def test_ui_serves_only_vault_notes(memory, tmp_path):
    memory.save("souvenir", "Chat", "Tom.")
    (memory.root / ".trash").mkdir()
    (memory.root / ".trash" / "Vieux.md").write_text("x", encoding="utf-8")
    server = start_ui(memory_bus := EventBus(), 0, host="127.0.0.1", memory=memory)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        notes = json.load(urlopen(f"{base}/memory"))["notes"]
        assert "Accueil" in notes and "Souvenirs/Chat" in notes and not any("Vieux" in n for n in notes)
        assert b"Tom." in urlopen(f"{base}/memory/note?path={quote('Souvenirs/Chat')}").read()
        for bad in ("../secret", ".trash/Vieux", ""):
            with pytest.raises(HTTPError):
                urlopen(f"{base}/memory/note?path={quote(bad)}")
    finally:
        server.shutdown()


@pytest.mark.parametrize("heard, expected", [
    ("montre la mémoire", "Montrer la mémoire"), ("montre mes tâches", "Montrer les tâches"), ("ferme la mémoire", "Fermer la mémoire"),
    ("montre la caméra rabbit", "Voir la caméra rabbit"), ("ferme la caméra", "Fermer la caméra"), ("ferme la vidéo", "Fermer la caméra"),
])
def test_memory_voice_commands_do_not_clash_with_the_camera(heard, expected):
    assert best_match(heard, load_skills(SKILLS), 0.8).skill.name == expected


def test_show_memory_publishes_an_event(memory):
    memory.save("souvenir", "Chat", "Tom.")
    bus = EventBus()
    subscriber, _ = bus.subscribe()
    router = type("R", (), {"bus": bus})()
    show = {t.name: t for t in build_tools(router, {}, None, lambda: (), "ai", memory)}["show_memory"]
    show.handler({"note": "chat"})
    assert subscriber.get(timeout=1)["path"] == "Souvenirs/Chat"
    with pytest.raises(ValueError):
        show.handler({"note": "inconnu"})
