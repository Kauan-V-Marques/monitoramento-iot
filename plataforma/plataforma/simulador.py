"""Simulated machines publishing telemetry over MQTT (to test without hardware).

python -m plataforma.simulador --broker localhost --maquinas 4

Each machine follows a profile: normal, slowly overheating, a wearing bearing
(growing vibration) or intermittent vibration peaks, so the alerts show up.
"""

import argparse
import asyncio
import json
import math
import random
from dataclasses import dataclass

import aiomqtt

PERFIS = ["normal", "superaquecimento", "rolamento", "normal", "intermitente"]
TIPOS = ["torno", "fresa", "prensa", "compressor", "esteira"]


def nome_maquina(indice: int) -> str:
    """torno-01, fresa-02, ..., esteira-05, torno-06...: unique for any number of machines."""
    return f"{TIPOS[indice % len(TIPOS)]}-{indice + 1:02d}"


@dataclass
class MaquinaSimulada:
    nome: str
    perfil: str
    semente: int
    passo: int = 0

    def __post_init__(self):
        self.rng = random.Random(self.semente)
        self.rpm_nominal = self.rng.choice([900, 1200, 1450, 1750])

    def leitura(self) -> dict:
        """Next reading: baseline + noise + the profile's fault."""
        self.passo += 1
        t = self.passo
        temperatura = 45 + 6 * math.sin(t / 40) + self.rng.gauss(0, 0.8)
        vibracao = 0.25 + self.rng.gauss(0, 0.03)
        corrente = 6 + 0.8 * math.sin(t / 25) + self.rng.gauss(0, 0.2)

        if self.perfil == "superaquecimento":
            temperatura += min(45, t * 0.25)  # rises slowly until it crosses the threshold
        elif self.perfil == "rolamento":
            vibracao += min(1.2, (t / 120) ** 2)  # wear accelerates
        elif self.perfil == "intermitente" and (t // 30) % 4 == 3:
            vibracao += 0.9  # periodic peaks

        return {
            "maquina": self.nome,
            "temperatura_c": round(temperatura, 2),
            "vibracao_rms_g": round(max(0.0, vibracao), 3),
            "corrente_a": round(max(0.0, corrente), 2),
            "rpm": round(self.rpm_nominal + self.rng.gauss(0, 8)),
        }


def criar_maquinas(quantidade: int, semente: int = 7) -> list[MaquinaSimulada]:
    """Deterministic fleet: the same ``semente`` always yields the same readings."""
    if quantidade < 1:
        raise ValueError("quantidade precisa ser pelo menos 1")
    return [MaquinaSimulada(nome_maquina(i), PERFIS[i % len(PERFIS)], semente + i) for i in range(quantidade)]


async def simular(broker: str, porta: int, quantidade: int, intervalo: float, leituras: int | None) -> None:
    maquinas = criar_maquinas(quantidade)
    async with aiomqtt.Client(broker, porta, identifier="simulador") as cliente:
        for m in maquinas:
            await cliente.publish(f"fabrica/{m.nome}/status", "online", qos=1, retain=True)
        enviadas = 0
        while leituras is None or enviadas < leituras:
            for m in maquinas:
                await cliente.publish(f"fabrica/{m.nome}/telemetria", json.dumps(m.leitura()), qos=1)
            enviadas += 1
            await asyncio.sleep(intervalo)


def _positivo(tipo):
    def converter(texto: str):
        valor = tipo(texto)
        if valor <= 0:
            raise argparse.ArgumentTypeError(f"precisa ser maior que zero: {texto}")
        return valor

    return converter


def criar_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--broker", default="localhost")
    parser.add_argument("--porta", type=_positivo(int), default=1883)
    parser.add_argument("--maquinas", type=_positivo(int), default=4)
    parser.add_argument("--intervalo", type=_positivo(float), default=1.0, help="seconds between readings")
    parser.add_argument(
        "--leituras", type=_positivo(int), default=None, help="stop after N rounds (default: run forever)"
    )
    return parser


def main() -> None:
    args = criar_parser().parse_args()
    asyncio.run(simular(args.broker, args.porta, args.maquinas, args.intervalo, args.leituras))


if __name__ == "__main__":
    main()
