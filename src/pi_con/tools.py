from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

from . import images
from .ha import device_list
from .memory import CONFIDENCES, FOLDERS, STATES, STATUSES, Memory
from .skills import Skill, normalize


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict
    handler: Callable[[dict], str]
    read_only: bool = False


# The only pages the screen may embed. The model supplies coordinates, never an address.
EMBEDS = {
    "weather": "https://embed.windy.com/embed2.html?lat={lat}&lon={lon}&detailLat={lat}&detailLon={lon}&zoom=8&level=surface&overlay=rain&product=ecmwf&marker=true&detail=true&metricWind=km%2Fh&metricTemp=%C2%B0C",
    "map": "https://www.openstreetmap.org/export/embed.html?bbox={west}%2C{south}%2C{east}%2C{north}&layer=mapnik&marker={lat}%2C{lon}",
}


def embed_url(view: str, latitude: object, longitude: object) -> str:
    try:
        lat, lon = float(latitude), float(longitude)
    except (TypeError, ValueError):
        raise ValueError("a view needs latitude and longitude") from None
    if view not in EMBEDS or not (-85 <= lat <= 85 and -180 <= lon <= 180):  # also refuses NaN and infinity
        raise ValueError("unknown view or impossible coordinates")
    return EMBEDS[view].format(lat=round(lat, 4), lon=round(lon, 4), west=round(lon - .06, 4), south=round(lat - .04, 4), east=round(lon + .06, 4), north=round(lat + .04, 4))


def _slug(text: str) -> str:
    return "_".join(normalize(text)) or "skill"


def build_tools(router, cameras: dict[str, str], ha, skills: Callable[[], tuple[Skill, ...]], flag: str, memory: Memory | None = None) -> list[Tool]:
    """What a remote assistant may do. An allowlist: camera show/hide, the device list, and the skills that set `flag` (\"mcp\" or \"ai\") to true."""
    tools: list[Tool] = []

    def show_camera(args: dict) -> str:
        name = args.get("camera")
        if name not in cameras:
            raise ValueError(f"unknown camera {name!r}; choose one of {', '.join(cameras)}")
        return router.run_skill(Skill(f"Camera {name}", (), {"type": "camera", "camera": name}))

    if cameras:
        tools.append(Tool(
            "show_camera", "Show a home camera's live video on the Raspberry Pi's screen.",
            {"type": "object", "properties": {"camera": {"type": "string", "enum": list(cameras)}}, "required": ["camera"], "additionalProperties": False},
            show_camera,
        ))
        tools.append(Tool(
            "hide_camera", "Close the camera video on the Pi's screen. It does not remove a picture shown with show_image (use hide_image).",
            {"type": "object", "properties": {}, "additionalProperties": False},
            lambda _args: router.run_skill(Skill("Fermer la caméra", (), {"type": "camera_hide"})),
        ))

    def list_devices(_args: dict) -> str:
        if ha is None:
            return "Home Assistant is not configured"
        devices = device_list(ha.states(), cameras)
        return json.dumps([{"name": d["name"], "type": d["domain"], "state": d["state"]} for d in devices], ensure_ascii=False)

    tools.append(Tool(
        "list_devices", "List the devices Home Assistant knows about (cameras, lights, sensors) with their state.",
        {"type": "object", "properties": {}, "additionalProperties": False}, list_devices, read_only=True,
    ))

    bus = getattr(router, "bus", None)
    if flag == "ai" and bus is not None:  # for the assistant in a conversation only: the remote MCP clients keep their narrow list
        def show_image(args: dict) -> str:
            query = str(args.get("query", "")).strip()
            if not query:
                raise ValueError("query is required")
            found = images.find_image(query)
            if found is None:
                return f"No picture found for {query!r}. Say so; do not describe one as if it was on the screen."
            bus.publish("image", persist=False, **found)
            return f"A picture of '{found['title']}' ({found['source']}) is now shown on the Pi's screen."

        tools.append(Tool(
            "show_image",
            "Search the web (Wikipedia / Wikimedia Commons) for a picture and show it on the Pi's screen. Use it when asked to show, "
            "see or display a person, animal, place, object or character. Only when the user asks to SEE something, never to illustrate an "
            "answer (a weather or news question is not a request for a picture). The query is a short subject, e.g. 'Pikachu', 'tour Eiffel'.",
            {"type": "object", "properties": {"query": {"type": "string", "description": "what to show, 1 to 4 words"}}, "required": ["query"], "additionalProperties": False},
            show_image, read_only=True,
        ))
        def show_on_screen(args: dict) -> str:
            title, body = str(args.get("title", "")).strip(), str(args.get("text", "")).strip()
            if not title or not body:
                raise ValueError("a title and a text are required")
            embed = embed_url(args["view"], args.get("latitude"), args.get("longitude")) if args.get("view") else ""
            bus.publish("card", persist=False, title=title[:120], text=body[:3000], embed=embed)
            return "Shown on the screen. The user mainly LISTENS: now also give the answer itself aloud (the key facts, one to three sentences), never only that it is displayed."

        tools.append(Tool(
            "show_on_screen",
            "Show information on the Pi's screen as a card. Use it when the user asks to see information, or when the answer is a forecast, "
            "a list or figures that are hard to follow by ear. One card per answer. Never for small talk or a one-sentence answer. It can include a live "
            "map or weather map of a place (give its coordinates); for the weather of a place, include view=weather.",
            {"type": "object", "properties": {
                "title": {"type": "string"},
                "text": {"type": "string", "description": "in French; short lines, '- ' lists and **bold** allowed"},
                "view": {"type": "string", "enum": list(EMBEDS)},
                "latitude": {"type": "number"}, "longitude": {"type": "number"},
            }, "required": ["title", "text"], "additionalProperties": False},
            show_on_screen, read_only=True,
        ))
        tools.append(Tool(
            "hide_image", "Remove the picture or card currently shown on the Pi's screen. Use it only when the user asks to remove or close it.",
            {"type": "object", "properties": {}, "additionalProperties": False},
            lambda _args: bus.publish("image_hide", persist=False) and "The picture was removed from the screen.",
        ))
        tools.append(Tool(
            "end_conversation",
            "Call this when the user says goodbye or wants to stop (au revoir, à plus tard, c'est tout, merci c'est bon): the assistant "
            "stops listening for a follow-up and waits for the wake word again. Then say a short goodbye.",
            {"type": "object", "properties": {}, "additionalProperties": False},
            lambda _args: bus.publish("conversation_end", persist=False) and "ok: no follow-up will be listened for",
        ))

    if flag == "ai" and memory is not None:  # private: never offered to the remote MCP clients
        tools.extend(_memory_tools(memory))
        if bus is not None:
            def show_memory(args: dict) -> str:
                wanted = str(args.get("note", "")).strip().strip("/")
                if wanted and wanted not in FOLDERS.values() and wanted != "Conversations":
                    found = [name for name in memory.browse() if normalize(wanted) in (normalize(name), normalize(name.rsplit("/", 1)[-1]))]
                    if not found:
                        raise ValueError(f"no note named {wanted!r}")
                    wanted = found[0]
                bus.publish("memory", persist=False, action="show", path=wanted)
                return "The memory is now shown on the Pi's screen."

            tools.append(Tool(
                "show_memory", "Open the memory notes on the Pi's screen so the user can browse them: the whole vault, one folder or one note.",
                {"type": "object", "properties": {"note": {"type": "string", "description": "folder, note title or Folder/Title; empty for the home page"}}, "additionalProperties": False},
                show_memory, read_only=True,
            ))

    taken = {tool.name for tool in tools}
    for skill in skills():
        name = _slug(skill.name)
        if getattr(skill, flag) and skill.action["type"] in ("command", "ha_service") and name not in taken:
            taken.add(name)
            tools.append(Tool(
                name, skill.description or f"{skill.name}. Same as saying: {skill.phrases[0]}.",
                {"type": "object", "properties": {}, "additionalProperties": False},
                lambda _args, skill=skill: router.run_skill(skill),
            ))
    return tools


def _memory_tools(memory: Memory) -> list[Tool]:
    def text(description: str, values: tuple[str, ...] = ()) -> dict:
        return {"type": "string", "description": description, **({"enum": list(values)} if values else {})}

    def schema(required: list[str], **properties: dict) -> dict:
        return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}

    def save(args: dict) -> str:
        saved = memory.save(
            args.get("type", ""), args.get("title", ""), args.get("content", ""), status=args.get("statut", ""),
            state=args.get("etat", ""), next_action=args.get("prochaine_action"), confidence=args.get("confiance", ""),
        )
        return f"saved in {saved}"

    return [
        Tool(
            "memory_search", "Search your long-term memory: past conversations and notes. Returns excerpts with their source.",
            schema(["query"], query=text("key words, in French")), lambda a: memory.search(str(a.get("query", ""))), read_only=True,
        ),
        Tool(
            "memory_read", "Read one whole note or conversation day, to check the details.",
            schema(["note"], note=text("title, Folder/Title or a date YYYY-MM-DD")), lambda a: memory.read(str(a.get("note", "")))[-4000:], read_only=True,
        ),
        Tool(
            "memory_save",
            "Create a memory note, or update it by giving the same type and title: content replaces the previous text, which is kept in its history.",
            schema(
                ["type", "title", "content"],
                type=text("kind of note", tuple(FOLDERS)), title=text("short title in French"),
                content=text("the whole current content, in French"), statut=text("how certain it is", STATUSES),
                etat=text("tasks only", STATES), prochaine_action=text("tasks only: what to do next"),
                confiance=text("knowledge only", CONFIDENCES),
            ),
            save,
        ),
        Tool(
            "memory_forget", "Delete a memory note. Only when the user asks to forget or delete it.",
            schema(["note"], note=text("title or Folder/Title")), lambda a: f"moved to the trash: {memory.forget(str(a.get('note', '')))}",
        ),
    ]
