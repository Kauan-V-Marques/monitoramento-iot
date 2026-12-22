"""Settings read from environment variables (all optional)."""

import os
from dataclasses import dataclass

VERDADEIROS = {"1", "true", "t", "yes", "y", "on", "sim", "s"}
FALSOS = {"0", "false", "f", "no", "n", "off", "nao", "não"}


def ler_bool(valor: str | None, padrao: bool) -> bool:
    """Parse a boolean env var tolerantly ("true", "1", "yes", "on"...; case-insensitive).

    An empty/missing value returns ``padrao``; anything unrecognized raises ``ValueError``
    so a typo such as ``MQTT_ATIVO=ture`` fails loudly instead of silently disabling MQTT.
    """
    if valor is None or not valor.strip():
        return padrao
    normalizado = valor.strip().lower()
    if normalizado in VERDADEIROS:
        return True
    if normalizado in FALSOS:
        return False
    raise ValueError(f"valor booleano inválido: {valor!r}")


@dataclass(frozen=True)
class Config:
    database_url: str = "postgresql://iot:iot@localhost:5432/iot"
    mqtt_host: str = "localhost"
    mqtt_porta: int = 1883
    mqtt_ativo: bool = True
    mqtt_client_id: str = "plataforma-ingestor"
    retencao_dias: int = 30  # 0 disables the retention job
    tensao_v: float = 380.0  # line voltage used to estimate energy from the current
    fator_potencia: float = 0.85

    def __post_init__(self) -> None:
        if self.retencao_dias < 0:
            raise ValueError("RETENCAO_DIAS não pode ser negativo")
        if self.tensao_v <= 0:
            raise ValueError("TENSAO_V precisa ser positiva")
        if not 0 < self.fator_potencia <= 1:
            raise ValueError("FATOR_POTENCIA precisa estar entre 0 e 1")

    @classmethod
    def do_ambiente(cls) -> "Config":
        """Build the configuration from ``DATABASE_URL``, ``MQTT_HOST``, ``MQTT_PORT``,
        ``MQTT_ATIVO``, ``MQTT_CLIENT_ID``, ``RETENCAO_DIAS``, ``TENSAO_V`` and ``FATOR_POTENCIA``."""
        padrao = cls()
        return cls(
            database_url=os.environ.get("DATABASE_URL") or padrao.database_url,
            mqtt_host=os.environ.get("MQTT_HOST") or padrao.mqtt_host,
            mqtt_porta=int(os.environ.get("MQTT_PORT") or padrao.mqtt_porta),
            mqtt_ativo=ler_bool(os.environ.get("MQTT_ATIVO"), padrao.mqtt_ativo),
            mqtt_client_id=os.environ.get("MQTT_CLIENT_ID") or padrao.mqtt_client_id,
            retencao_dias=int(os.environ.get("RETENCAO_DIAS") or padrao.retencao_dias),
            tensao_v=float(os.environ.get("TENSAO_V") or padrao.tensao_v),
            fator_potencia=float(os.environ.get("FATOR_POTENCIA") or padrao.fator_potencia),
        )
