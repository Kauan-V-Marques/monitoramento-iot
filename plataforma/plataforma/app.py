"""REST API + WebSocket + web dashboard."""

import asyncio
import json
import logging
import math
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from importlib import resources

import aiomqtt
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from plataforma.agregacao import INTERVALOS
from plataforma.banco import Repositorio
from plataforma.config import Config
from plataforma.ingestao import Ingestor
from plataforma.metricas import CONTENT_TYPE_LATEST, Metricas
from plataforma.modelos import ID_MAQUINA, Comando, Limites
from plataforma.tempo_real import Hub

log = logging.getLogger("plataforma.app")

VERSAO = "1.2.0"
INTERVALO_RETENCAO_S = 3600


def _utc(valor: datetime | None) -> datetime | None:
    if valor is not None and valor.tzinfo is None:
        return valor.replace(tzinfo=UTC)
    return valor


def janela(
    inicio: datetime | None, fim: datetime | None, padrao: timedelta, maximo: timedelta
) -> tuple[datetime, datetime]:
    """Resolve an optional ``[inicio, fim)`` window (naive values are UTC) and validate it."""
    fim = _utc(fim) or datetime.now(UTC)
    inicio = _utc(inicio) or fim - padrao
    if inicio >= fim:
        raise HTTPException(422, "'inicio' precisa ser anterior a 'fim'.")
    if fim - inicio > maximo:
        raise HTTPException(422, f"Janela máxima: {maximo.days} dias.")
    return inicio, fim


async def tarefa_retencao(repo: Repositorio, metricas: Metricas, dias: int, intervalo_s: float) -> None:
    """Apply the retention policy now and then every ``intervalo_s`` seconds, never crashing."""
    while True:
        try:
            removidos = await repo.aplicar_retencao(dias)
            for tabela, quantidade in removidos.items():
                metricas.retencao.labels(tabela).inc(quantidade)
            log.info("retenção de %s dias aplicada: %s", dias, removidos)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("falha ao aplicar a retenção")
        await asyncio.sleep(intervalo_s)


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
    metricas = Metricas()
    ingestor = Ingestor(repo, hub, metricas=metricas)

    @asynccontextmanager
    async def ciclo_de_vida(app: FastAPI):
        await repo.abrir()
        await ingestor.restaurar_alertas()
        tarefas = []
        if mqtt_ativo:
            tarefas.append(asyncio.create_task(ingestor.rodar(mqtt_host, mqtt_porta, config.mqtt_client_id)))
        if config.retencao_dias > 0:
            tarefas.append(
                asyncio.create_task(
                    tarefa_retencao(repo, metricas, config.retencao_dias, INTERVALO_RETENCAO_S)
                )
            )
        yield
        for tarefa in tarefas:
            tarefa.cancel()
        await asyncio.gather(*tarefas, return_exceptions=True)
        await repo.fechar()

    app = FastAPI(title="Monitoramento de Máquinas", version=VERSAO, lifespan=ciclo_de_vida)
    app.state.repo, app.state.hub, app.state.ingestor = repo, hub, ingestor
    app.state.metricas, app.state.config = metricas, config

    async def maquina_existente(maquina_id: str) -> dict:
        if not re.match(ID_MAQUINA, maquina_id) or not (maquina := await repo.maquina(maquina_id)):
            raise HTTPException(404, "Máquina não encontrada.")
        return maquina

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
            "armazenamento": repo.motor.nome,
            "versao": VERSAO,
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
            maquina_id,
            limites.limite_temperatura_c,
            limites.limite_vibracao_g,
            limites.limite_corrente_a,
            mudar_corrente=limites.muda_corrente,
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

    @app.get("/api/resumo")
    async def resumo():
        """Fleet overview: machines online/silent, open alerts and ingestion rate."""
        return await repo.resumo()

    @app.get("/api/maquinas/{maquina_id}/agregado")
    async def agregado(
        maquina_id: str,
        inicio: datetime | None = None,
        fim: datetime | None = None,
        intervalo: str = Query("15m", pattern="^(" + "|".join(INTERVALOS) + ")$"),
    ):
        """Downsampled series (avg/min/max per bucket) built from the 1-minute aggregate.

        Defaults to the last 24 hours; windows up to 90 days.
        """
        await maquina_existente(maquina_id)
        inicio, fim = janela(inicio, fim, timedelta(hours=24), timedelta(days=90))
        pontos = await repo.agregado(maquina_id, inicio, fim, INTERVALOS[intervalo])
        return {
            "maquina": maquina_id,
            "inicio": inicio,
            "fim": fim,
            "intervalo": intervalo,
            "origem": "continuous_aggregate" if repo.motor.timescale else "view",
            "pontos": pontos,
        }

    @app.get("/api/maquinas/{maquina_id}/indicadores")
    async def indicadores(
        maquina_id: str,
        inicio: datetime | None = None,
        fim: datetime | None = None,
        horas: int = Query(24, ge=1, le=24 * 31),
    ):
        """Operational KPIs: data coverage, utilization, percentiles, energy and alert MTTR."""
        await maquina_existente(maquina_id)
        inicio, fim = janela(inicio, fim, timedelta(hours=horas), timedelta(days=31))
        dados = await repo.indicadores(maquina_id, inicio, fim)
        leituras, minutos, alertas = dados["leituras"], dados["minutos"], dados["alertas"]
        minutos_janela = round((fim - inicio).total_seconds() / 60)
        com_dados, operando = minutos["com_dados"], minutos["operando"]
        # Three-phase active power P = sqrt(3) * V * I * PF, integrated over the observed minutes
        energia = math.sqrt(3) * config.tensao_v * config.fator_potencia * minutos["ampere_hora"] / 1000
        p95 = lambda valor, casas: None if valor is None else round(valor, casas)  # noqa: E731
        return {
            "maquina": maquina_id,
            "inicio": inicio,
            "fim": fim,
            "leituras": leituras["leituras"],
            "primeira_leitura": leituras["primeira"],
            "ultima_leitura": leituras["ultima"],
            "disponibilidade": {
                "minutos_janela": minutos_janela,
                "minutos_com_dados": com_dados,
                "minutos_operando": operando,
                "cobertura_dados_pct": round(100 * com_dados / minutos_janela, 1) if minutos_janela else 0.0,
                "utilizacao_pct": round(100 * operando / com_dados, 1) if com_dados else None,
            },
            "temperatura_c": {
                "media": leituras["temperatura_media"],
                "p95": p95(leituras["temperatura_p95"], 2),
                "max": leituras["temperatura_max"],
            },
            "vibracao_rms_g": {
                "media": leituras["vibracao_media"],
                "p95": p95(leituras["vibracao_p95"], 3),
                "max": leituras["vibracao_max"],
            },
            "corrente_a": {
                "media": leituras["corrente_media"],
                "ampere_hora": round(minutos["ampere_hora"], 3),
            },
            "energia_kwh_estimada": round(energia, 3),
            "alertas": alertas,
        }

    @app.get("/api/maquinas/{maquina_id}/anomalias")
    async def anomalias(
        maquina_id: str,
        minutos: int = Query(60, ge=1, le=24 * 60),
        janela_leituras: int = Query(30, alias="janela", ge=5, le=500),
        z: float = Query(3.0, gt=0, le=10),
    ):
        """Statistical outliers (rolling z-score) in temperature, vibration and current.

        Complements the fixed thresholds: it flags readings that are unusual *for this machine*,
        even when still below the alarm limit.
        """
        await maquina_existente(maquina_id)
        inicio = datetime.now(UTC) - timedelta(minutes=minutos)
        minimo = max(5, janela_leituras // 2)
        encontradas = await repo.anomalias(maquina_id, inicio, janela_leituras, z, minimo)
        return {
            "maquina": maquina_id,
            "janela": janela_leituras,
            "limiar_z": z,
            "total": len(encontradas),
            "anomalias": encontradas,
        }

    @app.get("/api/maquinas/{maquina_id}/leituras.csv")
    async def exportar_leituras(maquina_id: str, inicio: datetime | None = None, fim: datetime | None = None):
        """Raw readings as CSV, streamed with ``COPY TO STDOUT`` (default: last 24 h, max 31 days)."""
        await maquina_existente(maquina_id)
        inicio, fim = janela(inicio, fim, timedelta(hours=24), timedelta(days=31))
        nome = f"leituras_{maquina_id}_{inicio:%Y%m%dT%H%M}_{fim:%Y%m%dT%H%M}.csv"
        return StreamingResponse(
            repo.exportar_csv(maquina_id, inicio, fim),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{nome}"'},
        )

    @app.get("/metrics", include_in_schema=False)
    async def metrics():
        """Prometheus scrape endpoint."""
        metricas.paineis.set(hub.conectados)
        metricas.alertas_ativos.set(len(ingestor.avaliador.ativos()))
        metricas.banco.set(1 if await repo.verificar() else 0)
        return Response(metricas.exportar(), media_type=CONTENT_TYPE_LATEST)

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
