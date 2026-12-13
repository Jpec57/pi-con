# 11 Memory

Pi-Con's long-term memory is a folder of Markdown notes, `memory/` in the app folder. It is an [Obsidian](https://obsidian.md) vault: open the folder as a vault, or read it with any editor. The files are the only store (no database), so what you edit by hand is what Pi-Con reads next. Code: `memory.py`. It follows modules B3, B4, B7 and the B5 catalogue of the master plan.

## Layout

| Path | Holds | Written by |
|---|---|---|
| `Accueil.md` | Home page: projects, open tasks, last days. **Regenerated, do not edit** | the app |
| `Conversations/AAAA/MM/AAAA-MM-JJ.md` | Everything said, one `## HH:MM:SS` heading per exchange | the app, in every mode |
| `Souvenirs/` | Preferences, facts, decisions | AI mode, you |
| `Projets/` | Objectives, choices, difficulties, next steps | AI mode, you |
| `Tâches/` | Tasks with `état` and `prochaine_action` | AI mode, you |
| `Connaissances/` | Notes with `confiance` | AI mode, you |
| `Compétences/` | One note per skill of `config/skills.json` (`généré: true`), plus manual ones | the app, AI mode, you |
| `.trash/` | Notes forgotten by voice (hidden in Obsidian) | the app |

Frontmatter: `type`, `créé`, `modifié`, `statut` (évoqué, proposé, décidé, exécuté, vérifié), `source` (link to the exchange it came from). Tasks: `état` (à faire, en cours, en attente, suspendue, terminée, annulée), `prochaine_action`. A task stays listed until `état` is `terminée` or `annulée`.

An update replaces the body and moves the previous text under `## Historique`. A generated skill note is rewritten when the skills change; remove its `généré: true` line to keep your own edits.

## Browsing it in the web UI

The book button in the header opens a read-only browser: folders on the left, the note on the right, `[[links]]` clickable. By voice: "montre la mémoire" (home page), "montre mes tâches / projets / souvenirs", "ferme la mémoire". These work locally in every mode. In AI mode the model can also open one note (`show_memory` tool).

The web UI has no login, so **anyone on the LAN can read the whole memory**.

## Recall

In AI mode, before each question, up to 2000 characters are added to the system prompt: open tasks, projects, notes and past exchanges sharing words with the question, and, when the short history is empty (restart or 2 minutes of silence), the last three exchanges. The model also has `memory_search`, `memory_read`, `memory_save` and `memory_forget`, and is told to save durable facts without being asked. These tools are not offered over MCP.

Search is by shared words (accents and plurals ignored), not meaning: "voiture" does not find "auto".

## Limits

- Notes are only extracted in AI mode; without it only the conversation is logged.
- Tasks are tracked, never executed or restarted by themselves.
- Conversations are kept forever. To erase them, delete the files. The same for `.trash/`.
- No encryption and no backup yet (plan lot R9). `deploy.sh` leaves `memory/` on the Pi untouched.
- Turn it off with `"memory": {"enabled": false}` in `config/settings.json`.
