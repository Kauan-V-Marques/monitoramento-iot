"""Alert rules with hysteresis.

An alert opens after N consecutive readings above the threshold and closes after N
consecutive readings at or below it. A single noisy reading never toggles the alarm,
and it does not "flicker" when the value oscillates around the threshold.
"""

from dataclasses import dataclass, field
from enum import StrEnum


class TipoAlerta(StrEnum):
    TEMPERATURA = "temperatura"
    VIBRACAO = "vibracao"
    CORRENTE = "corrente"


@dataclass(frozen=True)
class Evento:
    maquina: str
    tipo: TipoAlerta
    abriu: bool  # True = alert started; False = alert ended
    valor: float
    limite: float


@dataclass
class _Estado:
    ativo: bool = False
    seguidas: int = 0  # consecutive readings pointing against the current state


@dataclass
class AvaliadorAlertas:
    leituras_para_mudar: int = 3
    _estados: dict[tuple[str, TipoAlerta], _Estado] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # With 0 the alert would toggle on every reading, with no hysteresis at all
        if self.leituras_para_mudar < 1:
            raise ValueError("leituras_para_mudar precisa ser pelo menos 1")

    def avaliar(self, maquina: str, tipo: TipoAlerta, valor: float | None, limite: float) -> Evento | None:
        """Feed one reading; returns an ``Evento`` only when the alert opens or closes."""
        if valor is None:  # faulty sensor: decide nothing based on it
            return None

        estado = self._estados.setdefault((maquina, tipo), _Estado())
        fora_do_limite = valor > limite

        if fora_do_limite != estado.ativo:
            estado.seguidas += 1
        else:
            estado.seguidas = 0

        if estado.seguidas >= self.leituras_para_mudar:
            estado.ativo = not estado.ativo
            estado.seguidas = 0
            return Evento(maquina, tipo, estado.ativo, valor, limite)
        return None

    def restaurar(self, maquina: str, tipo: TipoAlerta) -> None:
        """Mark an alert as active (e.g. an alert still open in the database after a restart)."""
        self._estados[(maquina, tipo)] = _Estado(ativo=True)

    def ativos(self) -> set[tuple[str, TipoAlerta]]:
        """(machine, type) pairs whose alert is currently open."""
        return {chave for chave, estado in self._estados.items() if estado.ativo}
