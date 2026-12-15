"""Simulador e modelos sem banco nem broker: o simulador precisa gerar leituras
válidas e os perfis com defeito precisam de fato disparar os alertas padrão."""

import pytest
from pydantic import ValidationError

from plataforma.alertas import AvaliadorAlertas, TipoAlerta
from plataforma.modelos import Leitura
from plataforma.simulador import MaquinaSimulada, criar_maquinas

LIMITE_TEMPERATURA = 80.0  # mesmos padrões de banco.sql
LIMITE_VIBRACAO = 0.8


def alertas_abertos(maquina: MaquinaSimulada, leituras: int) -> set[TipoAlerta]:
    avaliador = AvaliadorAlertas()
    abertos = set()
    for _ in range(leituras):
        leitura = Leitura.model_validate(maquina.leitura())
        for tipo, valor, limite in (
            (TipoAlerta.TEMPERATURA, leitura.temperatura_c, LIMITE_TEMPERATURA),
            (TipoAlerta.VIBRACAO, leitura.vibracao_rms_g, LIMITE_VIBRACAO),
        ):
            evento = avaliador.avaliar(leitura.maquina, tipo, valor, limite)
            if evento and evento.abriu:
                abertos.add(tipo)
    return abertos


def test_mesma_semente_gera_as_mesmas_leituras():
    a, b = criar_maquinas(3), criar_maquinas(3)

    assert [m.leitura() for m in a] == [m.leitura() for m in b]


def test_nomes_unicos_ate_oito_maquinas():
    assert len({m.nome for m in criar_maquinas(8)}) == 8


def test_leituras_do_simulador_passam_na_validacao():
    for maquina in criar_maquinas(5):
        for _ in range(500):
            Leitura.model_validate(maquina.leitura())


@pytest.mark.parametrize(
    ("perfil", "esperado"),
    [
        ("normal", set()),
        ("superaquecimento", {TipoAlerta.TEMPERATURA}),
        ("rolamento", {TipoAlerta.VIBRACAO}),
        ("intermitente", {TipoAlerta.VIBRACAO}),
    ],
)
def test_perfis_disparam_os_alertas_esperados(perfil, esperado):
    maquina = MaquinaSimulada("torno-01", perfil, semente=7)

    assert alertas_abertos(maquina, 300) == esperado


@pytest.mark.parametrize(
    "dados",
    [
        {"maquina": "Torno 01", "vibracao_rms_g": 0.2, "corrente_a": 5},  # id inválido
        {"maquina": "torno-01", "vibracao_rms_g": -0.1, "corrente_a": 5},
        {"maquina": "torno-01", "vibracao_rms_g": 0.2, "corrente_a": 5, "temperatura_c": 500},
        {"maquina": "torno-01", "corrente_a": 5},  # vibração obrigatória
    ],
)
def test_leitura_rejeita_dados_invalidos(dados):
    with pytest.raises(ValidationError):
        Leitura.model_validate(dados)


def test_leitura_sem_horario_usa_a_hora_de_chegada():
    leitura = Leitura.model_validate({"maquina": "torno-01", "vibracao_rms_g": 0.2, "corrente_a": 5})

    assert leitura.temperatura_c is None
    assert leitura.instante().tzinfo is not None
