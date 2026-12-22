"""Prometheus metrics of the ingestion pipeline (``GET /metrics``).

Each app instance owns its registry, so several apps in one process (the test suite) never clash
on the global default registry.
"""

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST

__all__ = ["CONTENT_TYPE_LATEST", "Metricas"]


class Metricas:
    def __init__(self) -> None:
        self.registro = CollectorRegistry()
        self.mensagens = Counter(
            "iot_mensagens",
            "MQTT messages by kind (telemetria/status) and outcome (aceita/rejeitada/erro).",
            ["tipo", "resultado"],
            registry=self.registro,
        )
        self.leituras = Counter(
            "iot_leituras", "Stored readings per machine.", ["maquina"], registry=self.registro
        )
        self.alertas = Counter(
            "iot_alertas_eventos",
            "Alert transitions (aberto/encerrado) by type.",
            ["tipo", "evento"],
            registry=self.registro,
        )
        self.processamento = Histogram(
            "iot_processamento_segundos",
            "Time to validate, store and broadcast one telemetry message.",
            buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0),
            registry=self.registro,
        )
        self.alertas_ativos = Gauge(
            "iot_alertas_ativos", "Alerts currently open (in memory).", registry=self.registro
        )
        self.paineis = Gauge(
            "iot_paineis_conectados", "Dashboards connected over WebSocket.", registry=self.registro
        )
        self.banco = Gauge(
            "iot_banco_up", "1 when the database answered the last scrape.", registry=self.registro
        )
        self.retencao = Counter(
            "iot_retencao_removidos",
            "Rows (or chunks) removed by the retention job.",
            ["tabela"],
            registry=self.registro,
        )

    def exportar(self) -> bytes:
        return generate_latest(self.registro)
