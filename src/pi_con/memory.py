"""Long-term memory: a folder of Markdown notes that Obsidian opens as a vault. The files are the only store."""

from __future__ import annotations

import logging
import os
import re
import threading
import unicodedata
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from .events import EventBus
from .skills import Skill, normalize

logger = logging.getLogger(__name__)

FOLDERS = {"souvenir": "Souvenirs", "projet": "Projets", "tâche": "Tâches", "connaissance": "Connaissances", "compétence": "Compétences"}
STATUSES = ("évoqué", "proposé", "décidé", "exécuté", "vérifié")
STATES = ("à faire", "en cours", "en attente", "suspendue", "terminée", "annulée")
CONFIDENCES = ("faible", "moyenne", "élevée")
CLOSED = ("terminée", "annulée")
HISTORY = "\n\n## Historique\n"
CONTEXT_CHARS = 2000
STOP_WORDS = frozenset(
    "les des une aux que qui quoi est sont suis pour dans sur avec pas plus moi toi mon ton son mes tes ses nos vos notre votre "
    "cette ces elle ils nous vous leur quel quelle comment pourquoi quand alors donc mais aussi tout tous fait faire peux peut "
    "veux bien oui non merci jarvis est-ce etais ete avoir etre dit dis".split()
)


def _words(text: str) -> set[str]:
    """Searchable words: no accents, no stop words, plurals folded."""
    return {word.rstrip("sx") for word in normalize(text) if len(word) > 2 and word not in STOP_WORDS}


def _line(value: object) -> str:
    return " ".join(str(value).split())


def _title(value: object) -> str:
    """A file name that stays inside its folder and is a valid Obsidian link."""
    cleaned = re.sub(r'[/\\:*?"<>|#^\[\]\x00-\x1f]', " ", unicodedata.normalize("NFC", str(value)))
    cleaned = _line(cleaned).lstrip(". ")[:80].strip()
    if not cleaned:
        raise ValueError("a title is required")
    return cleaned


def _parse(text: str) -> tuple[dict[str, str], str]:
    """Frontmatter (simple `key: value` lines; lines we do not understand are kept as they are) and body."""
    if not text.startswith("---\n"):
        return {}, text.strip()
    head, sep, body = text[4:].partition("\n---\n")
    if not sep:
        return {}, text.strip()
    meta: dict[str, str] = {}
    for number, line in enumerate(head.splitlines()):
        key, colon, value = line.partition(":")
        if colon and key and not key[0].isspace() and not key.startswith("-"):
            meta[key] = value.strip().strip('"')
        else:
            meta[f"\x00{number}"] = line  # e.g. a list added by hand in Obsidian
    return meta, body.strip()


def _render(meta: dict[str, str], body: str) -> str:
    lines = []
    for key, value in meta.items():
        if key.startswith("\x00"):
            lines.append(value)
        elif value.startswith("[") and value.endswith("]]"):
            lines.append(f'{key}: "{value}"')  # a wikilink must be quoted to stay a link in Obsidian
        else:
            lines.append(f"{key}: {value}".rstrip())
    return "---\n" + "\n".join(lines) + f"\n---\n\n{body.strip()}\n"


class Memory:
    def __init__(self, root: str | Path, now: Callable[[], datetime] = datetime.now) -> None:
        self.root = Path(root)
        self.now = now
        self._lock = threading.RLock()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for folder in ("Conversations", *FOLDERS.values()):
            (self.root / folder).mkdir(exist_ok=True)
        self._home()

    # --- files ---

    def _write(self, path: Path, text: str) -> None:
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)

    def _read(self, path: Path) -> str:
        return path.read_text(encoding="utf-8", errors="replace")

    def _notes(self, *folders: str) -> list[Path]:
        """Markdown files of the vault (hidden ones such as .trash excluded); links leading outside are ignored."""
        root = self.root.resolve()
        found = []
        for folder in folders or ("Conversations", *FOLDERS.values()):
            for path in (self.root / folder).rglob("*.md"):
                if not any(part.startswith(".") for part in path.relative_to(self.root).parts) and path.resolve().is_relative_to(root):
                    found.append(path)
        return found

    def _find(self, name: str) -> Path:
        """A note by its title or `Folder/Title`. Only files listed by _notes can be named, so no path escapes the vault."""
        wanted = normalize(str(name).removesuffix(".md"))
        for path in sorted(self._notes()):
            relative = path.relative_to(self.root).with_suffix("")
            if wanted and wanted in (normalize(path.stem), normalize(str(relative))):
                return path
        raise ValueError(f"no note named {name!r}")

    def browse(self) -> dict[str, Path]:
        """Every note the UI may open, by its path in the vault without `.md`."""
        home = self.root / "Accueil.md"
        notes = [home] if home.is_file() and not home.is_symlink() else []
        return {path.relative_to(self.root).with_suffix("").as_posix(): path for path in [*notes, *sorted(self._notes())]}

    def note(self, name: str) -> str | None:
        """The text of a note listed by browse(), None for anything else."""
        with self._lock:
            path = self.browse().get(name)
            return None if path is None else self._read(path)

    # --- conversations ---

    def _day(self, moment: datetime) -> Path:
        return self.root / "Conversations" / f"{moment:%Y}" / f"{moment:%m}" / f"{moment:%Y-%m-%d}.md"

    def log(self, speaker: str, text: str) -> None:
        """Append to today's conversation. What the owner says opens a new `## HH:MM:SS` exchange."""
        text = _line(text)
        if not text:
            return
        with self._lock:
            moment = self.now()
            path = self._day(moment)
            new = not path.exists()
            if new:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(_render({"type": "conversation", "créé": f"{moment:%Y-%m-%d}"}, f"# {moment:%Y-%m-%d}"), encoding="utf-8")
            entry = f"**{speaker}** : {text}\n"
            if speaker == "Moi":
                entry = f"\n## {moment:%H:%M:%S}\n\n{entry}"
            with path.open("a", encoding="utf-8") as file:
                file.write(entry)
            if new:
                self._home()

    def _exchanges(self, path: Path) -> list[tuple[str, str]]:
        """(heading, text) of each exchange of one day."""
        parts = re.split(r"^## (.+)$", self._read(path), flags=re.M)
        return [(heading.strip(), body.strip()) for heading, body in zip(parts[1::2], parts[2::2])]

    def _source(self) -> str:
        path = self._day(self.now())
        exchanges = self._exchanges(path) if path.exists() else []
        return f"[[{path.stem}#{exchanges[-1][0]}]]" if exchanges else ""

    def start(self, bus: EventBus) -> None:
        subscriber, _ = bus.subscribe(after_id=1 << 62)  # live events only

        def loop() -> None:
            while True:
                event = subscriber.get()
                try:
                    self.record(event)
                except Exception:
                    logger.exception("Cannot log %s to the memory", event.get("type"))

        threading.Thread(target=loop, name="memory", daemon=True).start()

    def record(self, event: dict) -> None:
        kind = event["type"]
        if kind == "transcript":
            self.log("Moi", event.get("text", ""))
        elif kind in ("ai_reply", "say"):
            self.log("Jarvis", event.get("text", ""))
        elif kind == "status" and str(event.get("message", "")).startswith("✓ "):
            self.log("Action", event["message"][2:])

    # --- structured notes ---

    def save(self, kind: str, title: str, content: str, status: str = "", state: str = "", next_action: str | None = None, confidence: str = "") -> str:
        """Create a note or update it: the body is replaced and the previous one moves under `## Historique`."""
        if kind not in FOLDERS:
            raise ValueError(f"type must be one of {', '.join(FOLDERS)}")
        for label, value, allowed in (("statut", status, STATUSES), ("état", state, STATES), ("confiance", confidence, CONFIDENCES)):
            if value and value not in allowed:
                raise ValueError(f"{label} must be one of {', '.join(allowed)}")
        content = str(content).replace("## Historique", "Historique").strip()
        with self._lock:
            title = _title(title)
            path = self.root / FOLDERS[kind] / f"{title}.md"
            for other in self._notes(FOLDERS[kind]):
                if normalize(other.stem) == normalize(title):  # "Volets du salon" and "volets du salon" are one note
                    path = other
                    break
            moment = self.now()
            meta, body, history = {"type": kind, "créé": f"{moment:%Y-%m-%d}"}, "", ""
            if path.exists():
                old_meta, old = _parse(self._read(path))
                meta = old_meta or meta
                body, _, history = old.partition(HISTORY.strip())
                body, history = body.strip(), history.strip()
                meta.pop("généré", None)  # it now holds something the catalogue must not overwrite
                if content and body and content != body:
                    history = f"### {moment:%Y-%m-%d %H:%M}\n\n{body}\n\n{history}".strip()
            meta["modifié"] = f"{moment:%Y-%m-%d}"
            if status:
                meta["statut"] = status
            meta.setdefault("statut", "évoqué")
            if source := self._source():
                meta["source"] = source
            if kind == "tâche":
                if state:
                    meta["état"] = state
                meta.setdefault("état", "à faire")
                if next_action is not None:
                    meta["prochaine_action"] = _line(next_action)
            if confidence:
                meta["confiance"] = confidence
            text = content or body
            if history:
                text += HISTORY + "\n" + history
            self._write(path, _render(meta, text))
            self._home()
        return f"{FOLDERS[kind]}/{path.stem}"

    def read(self, name: str) -> str:
        with self._lock:
            return self._read(self._find(name))

    def forget(self, name: str) -> str:
        with self._lock:
            path = self._find(name)
            relative = path.relative_to(self.root)
            if relative.parts[0] == "Conversations":
                raise ValueError("conversations can only be erased by deleting the file by hand")
            target = self.root / ".trash" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                target = target.with_stem(f"{target.stem} {self.now():%Y%m%d-%H%M%S}")
            os.replace(path, target)
            self._home()
        return str(relative.with_suffix(""))

    # --- recall ---

    def _ranked(self, query: str, skip: str = "") -> list[tuple[str, str]]:
        """(source, excerpt) of the notes and exchanges sharing words with the query, best then newest first.

        shortcut: every file is read on each search; move to a SQLite FTS5 index if this gets slow.
        """
        words = _words(query)
        if not words:
            return []
        scored = []
        for path in self._notes():
            modified = path.stat().st_mtime
            if path.relative_to(self.root).parts[0] == "Conversations":
                for heading, body in self._exchanges(path):
                    if skip and f"**Moi** : {skip}" in body and heading == self._exchanges(path)[-1][0]:
                        continue  # the sentence being answered
                    score = len(words & _words(body))
                    if score:
                        scored.append((score, f"{path.stem} {heading}", f"{path.stem}#{heading}", body))
            else:
                meta, body = _parse(self._read(path))
                score = 2 * len(words & _words(path.stem)) + len(words & _words(body))
                if score:
                    facts = ", ".join(f"{key} {meta[key]}" for key in ("statut", "état", "confiance") if meta.get(key))
                    current = body.partition(HISTORY.strip())[0].strip()
                    source = f"{path.parent.name}/{path.stem}"
                    scored.append((score, f"{datetime.fromtimestamp(modified):%Y-%m-%d %H:%M:%S}", source, f"({facts}) {current}" if facts else current))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [(source, excerpt) for _, _, source, excerpt in scored]

    def search(self, query: str, limit: int = 8) -> str:
        with self._lock:
            found = self._ranked(query)[:limit]
        return "\n".join(f"- [[{source}]] {_line(excerpt)[:300]}" for source, excerpt in found) or "nothing found in memory"

    def _open(self, kind: str) -> list[tuple[str, dict[str, str]]]:
        notes = []
        for path in sorted(self._notes(FOLDERS[kind]), key=lambda p: p.stat().st_mtime, reverse=True):
            meta = _parse(self._read(path))[0]
            if meta.get("état") not in CLOSED:
                notes.append((path.stem, meta))
        return notes

    def context(self, text: str, resume: bool = False) -> str:
        """What to remind the model of before it answers `text`. `resume`: its own short history is empty."""
        with self._lock:
            sections: list[str] = []
            tasks = [
                f"- [[Tâches/{name}]] ({meta.get('état', 'à faire')}) {meta.get('prochaine_action', '')}".rstrip()
                for name, meta in self._open("tâche")[:5]
            ]
            if tasks:
                sections.append("Tâches ouvertes:\n" + "\n".join(tasks))
            projects = [f"- [[Projets/{name}]]" for name, _ in self._open("projet")[:5]]
            if projects:
                sections.append("Projets:\n" + "\n".join(projects))
            found = [f"- [[{source}]] {_line(excerpt)[:250]}" for source, excerpt in self._ranked(text, skip=_line(text))[:5]]
            if found:
                sections.append("Extraits:\n" + "\n".join(found))
            if resume:
                days = sorted(self._notes("Conversations"), key=lambda p: p.stem)[-2:]
                exchanges = [(day.stem, heading, body) for day in days for heading, body in self._exchanges(day)]
                if exchanges and f"**Moi** : {_line(text)}" in exchanges[-1][2]:
                    exchanges.pop()
                recent = [f"- {day} {heading[:5]} {_line(body)[:200]}" for day, heading, body in exchanges[-3:]]
                if recent:
                    sections.append("Derniers échanges:\n" + "\n".join(recent))
        return "\n\n".join(sections)[:CONTEXT_CHARS]

    # --- generated notes ---

    def sync_skills(self, skills: tuple[Skill, ...]) -> None:
        """One catalogue note per configured skill. Only notes still marked `généré: true` are rewritten or removed."""
        with self._lock:
            generated = {path for path in self._notes("Compétences") if _parse(self._read(path))[0].get("généré") == "true"}
            for skill in skills:
                path = self.root / "Compétences" / f"{_title(skill.name)}.md"
                if path.exists() and path not in generated:
                    continue
                generated.discard(path)
                body = "Phrases reconnues :\n" + "\n".join(f"- {_line(p)}" for p in skill.phrases) + f"\n\nAction : `{skill.action['type']}` (voir `config/skills.json`)"
                text = _render({"type": "compétence", "généré": "true", "statut": "exécuté"}, body)
                if not path.exists() or self._read(path) != text:
                    self._write(path, text)
            for stale in generated:  # the skill was removed or renamed
                stale.unlink()

    def _home(self) -> None:
        tasks = [f"- [[Tâches/{name}|{name}]] : {meta.get('état', '')} {meta.get('prochaine_action', '')}".rstrip() for name, meta in self._open("tâche")]
        projects = [f"- [[Projets/{name}|{name}]]" for name, _ in self._open("projet")]
        days = [f"- [[{path.stem}]]" for path in sorted(self._notes("Conversations"), key=lambda p: p.stem, reverse=True)[:7]]
        sections = "".join(
            f"\n## {heading}\n\n" + ("\n".join(lines) or "_Rien pour l'instant._") + "\n"
            for heading, lines in (("Projets", projects), ("Tâches ouvertes", tasks), ("Dernières conversations", days))
        )
        self._write(self.root / "Accueil.md", f"# Mémoire de Pi-Con\n\n_Page générée automatiquement : vos modifications ici seront remplacées._\n{sections}")
