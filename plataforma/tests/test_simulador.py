"""Simulator and models without database or broker: the simulator must produce valid
readings and the faulty profiles must actually trigger the default alerts."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from plataforma.alertas import AvaliadorAlertas, TipoAlerta
from plataforma.modelos import Leitura
from plataforma.simulador import MaquinaSimulada, criar_maquinas, criar_parser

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


def test_primeiros_nomes_seguem_o_padrao_da_frota():
    assert [m.nome for m in criar_maquinas(6)] == [
        "torno-01",
        "fresa-02",
        "prensa-03",
        "compressor-04",
        "esteira-05",
        "torno-06",
    ]


def test_nomes_continuam_unicos_e_validos_acima_de_oito_maquinas():
    nomes = [m.nome for m in criar_maquinas(25)]

    assert len(set(nomes)) == 25
    for nome in nomes:
        Leitura.model_validate({"maquina": nome, "vibracao_rms_g": 0.2, "corrente_a": 5})


def test_frota_vazia_e_recusada():
    with pytest.raises(ValueError):
        criar_maquinas(0)


@pytest.mark.parametrize("argumentos", [["--maquinas", "0"], ["--intervalo", "-1"], ["--leituras", "0"]])
def test_linha_de_comando_rejeita_valores_nao_positivos(argumentos):
    with pytest.raises(SystemExit):
        criar_parser().parse_args(argumentos)


def test_linha_de_comando_padrao():
    args = criar_parser().parse_args([])

    assert (args.broker, args.porta, args.maquinas, args.leituras) == ("localhost", 1883, 4, None)


def test_horario_sem_fuso_e_tratado_como_utc():
    leitura = Leitura.model_validate(
        {"maquina": "torno-01", "vibracao_rms_g": 0.2, "corrente_a": 5, "ts": "2026-05-01T10:00:00"}
    )

    assert leitura.instante() == datetime(2026, 5, 1, 10, 0, tzinfo=UTC)


def test_horario_com_fuso_e_preservado():
    leitura = Leitura.model_validate(
        {"maquina": "torno-01", "vibracao_rms_g": 0.2, "corrente_a": 5, "ts": "2026-05-01T07:00:00-03:00"}
    )

    assert leitura.instante() == datetime(2026, 5, 1, 10, 0, tzinfo=UTC)
