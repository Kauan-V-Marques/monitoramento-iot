"""Receive MQTT messages, store them, evaluate alerts and notify the live dashboard."""

import asyncio
import json
import logging
import re
import time

import aiomqtt
from pydantic import ValidationError

from plataforma.alertas import AvaliadorAlertas, TipoAlerta
from plataforma.banco import Repositorio
from plataforma.metricas import Metricas
from plataforma.modelos import ID_MAQUINA, Leitura
from plataforma.tempo_real import Hub

log = logging.getLogger("plataforma.ingestao")

TOPICO_TELEMETRIA = "fabrica/+/telemetria"
TOPICO_STATUS = "fabrica/+/status"
STATUS_VALIDOS = {"online": True, "offline": False}


class Ingestor:
    """Turns MQTT messages into rows, alert events and WebSocket pushes.

    Counters exposed by ``/api/saude``: ``recebidas`` (stored readings), ``rejeitadas``
    (invalid messages) and ``erros`` (valid messages that failed to process, e.g. database down).
    """

    def __init__(
        self,
        repo: Repositorio,
        hub: Hub,
        avaliador: AvaliadorAlertas | None = None,
        metricas: Metricas | None = None,
    ):
        self.repo = repo
        self.hub = hub
        self.avaliador = avaliador or AvaliadorAlertas()
        self.metricas = metricas or Metricas()
        self.recebidas = 0
        self.rejeitadas = 0
        self.erros = 0

    async def restaurar_alertas(self) -> None:
        """On restart, resume the alerts that were still open in the database."""
        for maquina, tipo in await self.repo.alertas_abertos():
            self.avaliador.restaurar(maquina, tipo)

    def _rejeitar(self, tipo_mensagem: str) -> None:
        self.rejeitadas += 1
        self.metricas.mensagens.labels(tipo_mensagem, "rejeitada").inc()

    async def processar(self, topico: str, payload: bytes) -> None:
        """Handle one message from ``fabrica/<machine>/{telemetria,status}``."""
        partes = topico.split("/")
        if len(partes) != 3 or partes[0] != "fabrica" or partes[2] not in ("telemetria", "status"):
            return  # not ours (e.g. the commands this platform publishes)
        maquina_topico, tipo_mensagem = partes[1], partes[2]
        if not re.match(ID_MAQUINA, maquina_topico):
            self._rejeitar(tipo_mensagem)
            log.warning("id de máquina inválido no tópico %s", topico)
            return

        if tipo_mensagem == "status":
            await self._processar_status(maquina_topico, payload)
            return

        inicio = time.perf_counter()
        try:
            leitura = Leitura.model_validate_json(payload)
        except ValidationError as erro:
            self._rejeitar(tipo_mensagem)
            log.warning("mensagem inválida em %s: %s", topico, erro.errors(include_url=False))
            return
        if leitura.maquina != maquina_topico:
            self._rejeitar(tipo_mensagem)
            log.warning("máquina do JSON (%s) difere do tópico (%s)", leitura.maquina, maquina_topico)
            return

        self.recebidas += 1
        maquina = await self.repo.registrar(leitura)
        self.metricas.mensagens.labels("telemetria", "aceita").inc()
        self.metricas.leituras.labels(leitura.maquina).inc()
        await self.hub.enviar(
            {"tipo": "leitura", **json.loads(leitura.model_dump_json()), "ts": leitura.instante().isoformat()}
        )

        for tipo, valor, limite in (
            (TipoAlerta.TEMPERATURA, leitura.temperatura_c, maquina["limite_temperatura_c"]),
            (TipoAlerta.VIBRACAO, leitura.vibracao_rms_g, maquina["limite_vibracao_g"]),
            (TipoAlerta.CORRENTE, leitura.corrente_a, maquina.get("limite_corrente_a")),
        ):
            if limite is None:  # rule disabled for this machine (current has no default limit)
                continue
            evento = self.avaliador.avaliar(leitura.maquina, tipo, valor, limite)
            if evento:
                await self.repo.registrar_evento(evento, leitura.instante())
                self.metricas.alertas.labels(tipo.value, "aberto" if evento.abriu else "encerrado").inc()
                log.info(
                    "alerta %s: %s em %s (%.2f / limite %.2f)",
                    "aberto" if evento.abriu else "encerrado",
                    tipo,
                    leitura.maquina,
                    valor,
                    limite,
                )
                await self.hub.enviar(
                    {
                        "tipo": "alerta",
                        "maquina": evento.maquina,
                        "alerta": tipo.value,
                        "aberto": evento.abriu,
                        "valor": evento.valor,
                        "limite": evento.limite,
                    }
                )
        self.metricas.processamento.observe(time.perf_counter() - inicio)

    async def _processar_status(self, maquina: str, payload: bytes) -> None:
        texto = payload.decode(errors="ignore").strip().lower()
        if texto not in STATUS_VALIDOS:
            self._rejeitar("status")
            log.warning("status inválido para %s: %r", maquina, texto[:40])
            return
        online = STATUS_VALIDOS[texto]
        self.metricas.mensagens.labels("status", "aceita").inc()
        # The retained "online" may arrive before the first reading: nothing to update yet
        if await self.repo.definir_online(maquina, online):
            await self.hub.enviar({"tipo": "status", "maquina": maquina, "online": online})

    async def processar_seguro(self, topico: str, payload: bytes) -> None:
        """``processar`` that never raises: one bad message must not stop the ingestion loop."""
        try:
            await self.processar(topico, payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.erros += 1
            tipo = topico.rsplit("/", 1)[-1] if topico.count("/") == 2 else "desconhecido"
            self.metricas.mensagens.labels(tipo, "erro").inc()
            log.exception("erro ao processar mensagem de %s", topico)

    async def rodar(self, host: str, porta: int, identificador: str = "plataforma-ingestor") -> None:
        """Stay connected to the broker forever, reconnecting with exponential backoff."""
        espera = 1
        while True:
            try:
                async with aiomqtt.Client(host, porta, identifier=identificador) as cliente:
                    await cliente.subscribe(TOPICO_TELEMETRIA, qos=1)
                    await cliente.subscribe(TOPICO_STATUS, qos=1)
                    log.info("conectado ao broker %s:%s", host, porta)
                    espera = 1
                    async for mensagem in cliente.messages:
                        await self.processar_seguro(str(mensagem.topic), bytes(mensagem.payload))
            except aiomqtt.MqttError as erro:
                log.warning("broker indisponível (%s); nova tentativa em %ss", erro, espera)
                await asyncio.sleep(espera)
                espera = min(espera * 2, 30)
