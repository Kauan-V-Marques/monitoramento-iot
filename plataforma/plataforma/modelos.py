"""Shape of the messages coming from the machines and of the API inputs."""

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

ID_MAQUINA = r"^[a-z0-9][a-z0-9-]{1,39}$"


class Leitura(BaseModel):
    """JSON published on fabrica/<machine>/telemetria."""

    model_config = ConfigDict(extra="ignore")

    maquina: str = Field(pattern=ID_MAQUINA)
    temperatura_c: float | None = Field(default=None, ge=-40, le=200)
    vibracao_rms_g: float = Field(ge=0, le=16)
    corrente_a: float = Field(ge=0, le=100)
    rpm: float = Field(default=0, ge=0, le=30_000)
    ts: datetime | None = None  # the ESP32 has no RTC: without ts, the arrival time is used

    @field_validator("ts")
    @classmethod
    def assume_utc(cls, valor: datetime | None) -> datetime | None:
        # A timestamp without offset would be read in the database server's time zone
        if valor is not None and valor.tzinfo is None:
            return valor.replace(tzinfo=UTC)
        return valor

    def instante(self) -> datetime:
        """When the reading happened (device timestamp or arrival time), always timezone-aware."""
        return self.ts or datetime.now(UTC)


class Limites(BaseModel):
    """Body of PUT /api/maquinas/{id}/limites.

    ``limite_corrente_a`` is optional: omitted keeps the current value, ``null`` disables the
    current alarm, a number enables it (overload / jam detection).
    """

    limite_temperatura_c: float = Field(gt=0, le=200)
    limite_vibracao_g: float = Field(gt=0, le=16)
    limite_corrente_a: float | None = Field(default=None, gt=0, le=100)

    @property
    def muda_corrente(self) -> bool:
        return "limite_corrente_a" in self.model_fields_set


class Comando(BaseModel):
    """Body of POST /api/maquinas/{id}/comando (new sampling interval)."""

    intervalo_ms: int = Field(ge=500, le=60_000)
