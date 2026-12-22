"""REST API + WebSocket + web dashboard."""

import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from importlib import resources

import aiomqtt
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from plataforma.banco import Repositorio
from plataforma.config import Config
from plataforma.ingestao import Ingestor
from plataforma.modelos import ID_MAQUINA, Comando, Limites
from plataforma.tempo_real import Hub

log = logging.getLogger("plataforma.app")


def criar_app(
    database_url: str | None = None,
    mqtt_host: str | None = None,
    mqtt_porta: int | None = None,
    mqtt_ativo: bool | None = None,
) -> FastAPI:
    """Application factory. Explicit arguments win over the environment (see ``Config``)."""
    config = Config.do_ambiente()
    database_url = database_url or config.database_url
    mqtt_host = mqtt_host or config.mqtt_host
    mqtt_porta = mqtt_porta or config.mqtt_porta
    if mqtt_ativo is None:
        mqtt_ativo = config.mqtt_ativo

    repo = Repositorio(database_url)
    hub = Hub()
    ingestor = Ingestor(repo, hub)

    @asynccontextmanager
    async def ciclo_de_vida(app: FastAPI):
        await repo.abrir()
        await ingestor.restaurar_alertas()
        tarefa = None
        if mqtt_ativo:
            tarefa = asyncio.create_task(ingestor.rodar(mqtt_host, mqtt_porta, config.mqtt_client_id))
        yield
        if tarefa:
            tarefa.cancel()
            await asyncio.gather(tarefa, return_exceptions=True)
        await repo.fechar()

    app = FastAPI(title="Monitoramento de Máquinas", version="1.1.0", lifespan=ciclo_de_vida)
    app.state.repo, app.state.hub, app.state.ingestor = repo, hub, ingestor

    @app.get("/api/saude")
    async def saude():
        """Health check: 200 when the database answers, 503 otherwise, plus ingestion counters."""
        banco_ok = await repo.verificar()
        corpo = {
            "status": "ok" if banco_ok else "degradado",
            "banco": "ok" if banco_ok else "indisponivel",
            "mensagens_recebidas": ingestor.recebidas,
            "mensagens_rejeitadas": ingestor.rejeitadas,
            "mensagens_com_erro": ingestor.erros,
            "paineis_conectados": hub.conectados,
        }
        return JSONResponse(corpo, status_code=200 if banco_ok else 503)

    @app.get("/api/maquinas")
    async def maquinas():
        """Every machine with its latest reading and number of open alerts."""
        return await repo.maquinas()

    @app.get("/api/maquinas/{maquina_id}/historico")
    async def historico(
        maquina_id: str,
        minutos: int = Query(30, ge=1, le=24 * 60),
        pontos: int = Query(60, ge=10, le=500),
    ):
        """Averages (max for vibration) per time bucket over the last ``minutos`` minutes."""
        if not await repo.maquina(maquina_id):
            raise HTTPException(404, "Máquina não encontrada.")
        passo = max(1, minutos * 60 // pontos)
        return await repo.historico(maquina_id, minutos, passo)

    @app.put("/api/maquinas/{maquina_id}/limites")
    async def definir_limites(maquina_id: str, limites: Limites):
        """Per-machine alert thresholds (used from the next reading on)."""
        maquina = await repo.definir_limites(
            maquina_id, limites.limite_temperatura_c, limites.limite_vibracao_g
        )
        if not maquina:
            raise HTTPException(404, "Máquina não encontrada.")
        return maquina

    @app.post("/api/maquinas/{maquina_id}/comando", status_code=202)
    async def enviar_comando(maquina_id: str, comando: Comando):
        """Publish a command (e.g. a new sampling interval) to the device over MQTT."""
        if not re.match(ID_MAQUINA, maquina_id) or not await repo.maquina(maquina_id):
            raise HTTPException(404, "Máquina não encontrada.")
        try:
            async with aiomqtt.Client(mqtt_host, mqtt_porta) as cliente:
                await cliente.publish(
                    f"fabrica/{maquina_id}/comando", json.dumps(comando.model_dump()), qos=1
                )
        except aiomqtt.MqttError as erro:
            log.warning("falha ao publicar comando para %s: %s", maquina_id, erro)
            raise HTTPException(503, "Broker MQTT indisponível.") from erro
        return {"enviado": True}

    @app.get("/api/alertas")
    async def alertas(
        abertos: bool = False,
        maquina: str | None = Query(None, pattern=ID_MAQUINA),
        limite: int = Query(50, ge=1, le=500),
    ):
        """Most recent alerts first; optionally only open ones and/or one machine."""
        return await repo.alertas(apenas_abertos=abertos, maquina=maquina, limite=limite)

    @app.websocket("/ws")
    async def tempo_real(ws: WebSocket):
        await hub.conectar(ws)
        try:
            while True:
                await ws.receive_text()  # mantém a conexão; o painel não envia nada
        except WebSocketDisconnect:
            pass
        finally:
            hub.desconectar(ws)

    estaticos = resources.files("plataforma").joinpath("painel")
    app.mount("/painel", StaticFiles(directory=str(estaticos)), name="painel")

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def inicio():
        return estaticos.joinpath("index.html").read_text(encoding="utf-8")

    return app
