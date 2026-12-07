from pathlib import Path
import json
import asyncio

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse, FileResponse
from fastapi.templating import Jinja2Templates
from fastapi.encoders import jsonable_encoder
from fastapi.staticfiles import StaticFiles

from cosmo.data.diagnostics.diagnostics_manager import (
    diagnostics_manager
)

from cosmo.data.database.repositories.memory_repository import (
    memory_repository
)

from cosmo.data.database.repositories.conversation_repository import (
    conversation_repository
)

from cosmo.data.database.repositories.event_repository import (
    event_repository
)

from cosmo.data.database.repositories.log_repository import (
    log_repository
)

from cosmo.cognition.memory.memory_manager import (
    memory_manager
)

from cosmo.vision.vision_manager import (
    vision_manager
)


BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"


app = FastAPI(
    title="Zenith Cosmo WebUI"
)

app.mount(
    "/static",
    StaticFiles(
        directory=str(STATIC_DIR)
    ),
    name="static"
)

templates = Jinja2Templates(
    directory=str(TEMPLATES_DIR)
)


@app.get("/")
async def dashboard(
    request: Request
):

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "request": request,
            "active_page": "dashboard"
        }
    )

@app.get("/api/status/compact")
async def api_status_compact():

    return JSONResponse(
        diagnostics_manager.compact_snapshot()
    )


@app.get("/api/llm/status")
async def api_llm_status():

    from cosmo.ai.llm.router import (
        get_llm_router
    )

    return JSONResponse(
        jsonable_encoder(
            get_llm_router().status()
        )
    )


@app.get("/api/status/stream")
async def api_status_stream():

    async def event_generator():

        while True:

            snapshot = diagnostics_manager.compact_snapshot()

            payload = json.dumps(
                snapshot,
                ensure_ascii=False,
                default=str
            )

            yield f"data: {payload}\n\n"

            await asyncio.sleep(
                1
            )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream"
    )


@app.get("/api/memories")
async def api_memories(
    limit: int = 50,
    category: str | None = None,
    search: str | None = None
):

    memories = memory_repository.get_recent_memories(
        user_id=memory_manager.default_user_id,
        limit=limit
    )

    result = [
        _row_to_dict(memory)
        for memory in memories
    ]

    if category:

        result = [
            memory
            for memory in result
            if memory.get("category") == category
        ]

    if search:

        normalized_search = search.lower()

        result = [
            memory
            for memory in result
            if normalized_search in str(
                memory.get(
                    "content",
                    ""
                )
            ).lower()
        ]

    return jsonable_encoder(
        result
    )


@app.get("/api/conversations")
async def api_conversations(
    limit: int = 50,
    role: str | None = None,
    search: str | None = None
):

    conversations = (
        conversation_repository
        .get_recent_conversation_context(
            user_id=memory_manager.default_user_id,
            limit=limit
        )
    )

    result = [
        _row_to_dict(message)
        for message in conversations
    ]

    if role:

        result = [
            message
            for message in result
            if message.get("role") == role
        ]

    if search:

        normalized_search = search.lower()

        result = [
            message
            for message in result
            if normalized_search in str(
                message.get(
                    "message",
                    ""
                )
            ).lower()
        ]

    return jsonable_encoder(
        result
    )


@app.get("/api/events")
async def api_events(
    limit: int = 50,
    event_type: str | None = None,
    search: str | None = None
):

    events = event_repository.get_recent_events(
        limit=limit,
        event_type=event_type
    )

    result = []

    for event in events:

        event_data = _row_to_dict(
            event
        )

        event_data["payload"] = _decode_event_payload(
            event_data.get("payload")
        )

        result.append(
            event_data
        )

    if search:

        normalized_search = search.lower()

        result = [
            event
            for event in result
            if (
                normalized_search in str(
                    event.get(
                        "type",
                        ""
                    )
                ).lower()
                or normalized_search in str(
                    event.get(
                        "payload",
                        ""
                    )
                ).lower()
            )
        ]

    return jsonable_encoder(
        result
    )


@app.get("/api/logs")
async def api_logs(
    limit: int = 200,
    level: str | None = None,
    search: str | None = None,
    logger_name: str | None = None,
    module: str | None = None,
    function: str | None = None,
):

    try:

        logs = log_repository.get_recent_logs(
            limit=limit,
            level=level,
            search=search,
            logger_name=logger_name,
            module=module,
            function=function
        )

        result = [
            _row_to_dict(log)
            for log in logs
        ]

        return jsonable_encoder(
            result
        )

    except Exception as error:

        return JSONResponse(
            {
                "error": str(
                    error
                )
            },
            status_code=500
        )


def _row_to_dict(
    row
) -> dict:

    return dict(
        row
    )


def _decode_event_payload(
    payload
):

    if payload is None:
        return None

    try:

        return json.loads(
            payload
        )

    except Exception:

        return payload

# =========================
# PESSOAS (F4.1)
# =========================

def _person_out(
    person: dict,
    current_id: int | None,
    repeated: set
) -> dict:

    # O nome não identifica ninguém: nome repetido aparece com o id.
    name = person["name"]
    duplicate = name.lower() in repeated

    return {
        "id": person["id"],
        "nome": name,
        "rotulo": f"{name} #{person['id']}" if duplicate else name,
        "nome_repetido": duplicate,
        "provisoria": bool(person.get("provisional")),
        "amostras": int(person.get("samples") or 0),
        "aparicoes": int(person.get("sightings") or 0),
        "visto_em": person.get("last_seen"),
        "criada_em": person.get("created_at"),
        "perguntas": int(person.get("ask_count") or 0),
        "na_frente": person["id"] == current_id,
        "memorias": int(person.get("memories") or 0),
        **_intimacy_out(person),
    }


def _intimacy_out(person: dict) -> dict:

    try:

        from cosmo.cognition.people.intimacy import intimacy, BAND_LABELS

        value = intimacy.value(person["id"])

        return {
            "intimidade": round(value, 1),
            "faixa": BAND_LABELS[intimacy.band(value)],
        }

    except Exception:
        return {"intimidade": None, "faixa": None}


@app.get("/api/persons/{person_id}/memories")
async def api_person_memories(
    person_id: int
):

    from cosmo.data.database.repositories.memory_repository import (
        memory_repository as repo
    )

    rows = repo.scoped_memories(person_id, limit=200)

    return JSONResponse(
        jsonable_encoder([
            {
                "id": row["id"],
                "categoria": row["category"],
                "conteudo": row["content"],
                "importancia": row["importance"],
                "criada_em": row["created_at"],
            }
            for row in rows
        ])
    )


@app.delete("/api/memories/{memory_id}")
async def api_memory_delete(
    memory_id: int
):

    from cosmo.data.database.repositories.memory_repository import (
        memory_repository as repo
    )

    if repo.get(memory_id) is None:
        return JSONResponse({"erro": "memória não encontrada"}, status_code=404)

    repo.delete_memory(memory_id)

    return JSONResponse({"ok": True, "id": memory_id})


@app.get("/api/persons")
async def api_persons():

    from cosmo.data.database.repositories.person_repository import (
        person_repository
    )

    from cosmo.vision.recognition.identity import face_identity

    status = face_identity.snapshot()
    current = status.get("current") or {}
    people = person_repository.list()

    names = [person["name"].lower() for person in people]
    repeated = {name for name in names if names.count(name) > 1}

    return JSONResponse(
        jsonable_encoder(
            {
                "pessoas": [
                    _person_out(person, current.get("person_id"), repeated)
                    for person in people
                ],
                "reconhecimento": status,
            }
        )
    )


@app.post("/api/persons/{person_id}/rename")
async def api_person_rename(
    person_id: int,
    request: Request
):

    from cosmo.data.database.repositories.person_repository import (
        person_repository
    )
    from cosmo.vision.recognition.identity import face_identity

    try:
        body = await request.json()

    except Exception:
        body = {}

    raw = str((body or {}).get("nome") or "").strip()[:60]

    if not raw:
        return JSONResponse({"erro": "nome vazio"}, status_code=400)

    if person_repository.get(person_id) is None:
        return JSONResponse({"erro": "pessoa não encontrada"}, status_code=404)

    # Pela WebUI vale qualquer nome digitado (só limpa espaços). Nome
    # repetido é permitido: renomear nunca junta pessoas.
    name = " ".join(raw.split())

    final_id = face_identity.rename(person_id, name)

    return JSONResponse({"ok": True, "id": final_id, "nome": name})


@app.post("/api/persons/{person_id}/merge")
async def api_person_merge(
    person_id: int,
    request: Request
):

    """Junta esta pessoa em outra (ação explícita; esta some)."""

    from cosmo.vision.recognition.identity import face_identity

    try:
        body = await request.json()
        target_id = int((body or {}).get("com"))

    except Exception:
        return JSONResponse({"erro": "informe o id da outra pessoa"}, status_code=400)

    try:
        final_id = face_identity.merge(person_id, target_id)

    except ValueError as error:
        return JSONResponse({"erro": str(error)}, status_code=400)

    return JSONResponse({"ok": True, "id": final_id})


@app.delete("/api/persons/{person_id}")
async def api_person_delete(
    person_id: int
):

    from cosmo.data.database.repositories.person_repository import (
        person_repository
    )
    from cosmo.vision.recognition.identity import face_identity

    if person_repository.get(person_id) is None:
        return JSONResponse({"erro": "pessoa não encontrada"}, status_code=404)

    face_identity.forget(person_id)

    return JSONResponse({"ok": True, "id": person_id})


@app.get("/pessoas")
async def persons_page(
    request: Request
):

    return templates.TemplateResponse(
        request,
        "persons.html",
        {
            "request": request,
            "active_page": "persons"
        }
    )


@app.get("/api/vision/status")
async def api_vision_status():

    # Snapshot cru da visão, incluindo camera_state (ok|black|dark|error|
    # unknown), frames pretos seguidos e reaberturas da câmera.
    try:

        return JSONResponse(
            jsonable_encoder(
                vision_manager.snapshot()
            )
        )

    except Exception as error:

        return JSONResponse(
            {
                "enabled": None,
                "camera_active": False,
                "camera_available": False,
                "camera_state": "error",
                "last_error": f"vision_status_error: {error}",
            }
        )


@app.get("/api/vision/snapshot")
async def api_vision_snapshot():

    snapshot = vision_manager.snapshot()

    snapshot_path = (
        snapshot.get(
            "last_snapshot_path"
        )
        or vision_manager.get_snapshot_path()
    )

    if not snapshot_path:

        return JSONResponse(
            {
                "error": "No vision snapshot path configured"
            },
            status_code=404
        )

    path = Path(
        snapshot_path
    )

    if not path.exists():

        return JSONResponse(
            {
                "error": "Vision snapshot file not found"
            },
            status_code=404
        )

    # A imagem pode ser velha (câmera preta/escura/com erro): o painel lê
    # snapshot_status/snapshot_file_at do status; aqui vão em cabeçalhos
    # para quem abre a imagem direto, e sem cache.
    served = vision_manager.camera_manager.served_snapshot_info(
        snapshot.get(
            "last_snapshot_path"
        )
    )

    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "no-store",
            "X-Snapshot-At": served["file_at"] or "",
            "X-Snapshot-Status": served["status"],
        }
    )

@app.get("/")
async def dashboard(  # noqa: F811 (rota duplicada; vale a 1ª)
    request: Request
):

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "request": request
        }
    )


@app.get("/vision")
async def vision_page(
    request: Request
):

    return templates.TemplateResponse(
        request,
        "vision.html",
        {
            "request": request,
            "active_page": "vision"
        }
    )


@app.get("/logs")
async def logs_page(
    request: Request
):

    return templates.TemplateResponse(
        request,
        "logs.html",
        {
            "request": request
        }
    )


@app.get("/events")
async def events_page(
    request: Request
):

    return templates.TemplateResponse(
        request,
        "events.html",
        {
            "request": request,
            "active_page": "events"
        }
    )


@app.get("/memory")
async def memory_page(
    request: Request
):

    return templates.TemplateResponse(
        request,
        "memory.html",
        {
            "request": request,
            "active_page": "memory"
        }
    )


@app.get("/conversations")
async def conversations_page(
    request: Request
):

    return templates.TemplateResponse(
        request,
        "conversations.html",
        {
            "request": request,
            "active_page": "conversations"
        }
    )


@app.get("/status")
async def status_page(
    request: Request
):

    return templates.TemplateResponse(
        request,
        "status.html",
        {
            "request": request,
            "active_page": "status"
        }
    )

@app.get("/logs")
async def logs_page(  # noqa: F811 (rota duplicada; vale a 1ª)
    request: Request
):

    return templates.TemplateResponse(
        request,
        "logs.html",
        {
            "request": request,
            "active_page": "logs"
        }
    )

