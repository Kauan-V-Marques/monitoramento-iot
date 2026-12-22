"""Downsampling, KPIs, anomaly detection, CSV export, retention, current alarm and metrics."""

import asyncio
import csv
import io
import json
import math
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from plataforma.app import janela, tarefa_retencao
from plataforma.metricas import Metricas


def minuto_redondo(minutos_atras: int) -> datetime:
    """Start of a whole minute ``minutos_atras`` minutes ago (UTC)."""
    agora = datetime.now(UTC).replace(second=0, microsecond=0)
    return agora - timedelta(minutes=minutos_atras)


def enviar(cliente, ts, maquina="torno-01", temp=50.0, vib=0.3, corrente=6.0, rpm=1450):
    payload = {
        "maquina": maquina,
        "temperatura_c": temp,
        "vibracao_rms_g": vib,
        "corrente_a": corrente,
        "rpm": rpm,
        "ts": ts.isoformat(),
    }
    cliente.portal.call(
        cliente.app.state.ingestor.processar, f"fabrica/{maquina}/telemetria", json.dumps(payload).encode()
    )


def test_agregado_reagrupa_os_baldes_de_um_minuto(cliente, atualizar):
    base = minuto_redondo(20)
    base -= timedelta(minutes=base.minute % 5)  # start of a 5-minute bucket
    # 5-minute bucket A: 3 readings in two different minutes; bucket B: 1 reading
    for segundos, temp, vib in [(0, 40, 0.2), (10, 50, 0.4), (70, 60, 0.3)]:
        enviar(cliente, base + timedelta(seconds=segundos), temp=temp, vib=vib)
    enviar(cliente, base + timedelta(minutes=5), temp=70, vib=0.9, rpm=0)
    atualizar()
    inicio = base.isoformat()

    corpo = cliente.get(
        "/api/maquinas/torno-01/agregado", params={"intervalo": "5m", "inicio": inicio}
    ).json()

    assert corpo["intervalo"] == "5m"
    assert corpo["origem"] in {"view", "continuous_aggregate"}
    primeiro, segundo = corpo["pontos"][:2]
    assert primeiro["leituras"] == 3
    assert primeiro["temperatura_media"] == pytest.approx(50.0)  # (40+50+60)/3, not avg of minute avgs
    assert (primeiro["temperatura_min"], primeiro["temperatura_max"]) == (40, 60)
    assert primeiro["vibracao_max"] == pytest.approx(0.4)
    assert primeiro["operando_pct"] == 100
    assert (segundo["leituras"], segundo["operando_pct"]) == (1, 0)


def test_agregado_valida_parametros(cliente, atualizar):
    enviar(cliente, datetime.now(UTC))
    atualizar()
    url = "/api/maquinas/torno-01/agregado"

    assert cliente.get(url, params={"intervalo": "7m"}).status_code == 422
    assert cliente.get("/api/maquinas/nao-existe/agregado").status_code == 404
    assert cliente.get("/api/maquinas/Maquina X/agregado").status_code == 404
    invertida = cliente.get(url, params={"inicio": "2026-01-02T00:00:00Z", "fim": "2026-01-01T00:00:00Z"})
    longa = cliente.get(url, params={"inicio": "2025-01-01T00:00:00Z", "fim": "2026-01-01T00:00:00Z"})
    assert invertida.status_code == 422
    assert longa.status_code == 422
    assert cliente.get(url).json()["pontos"][0]["leituras"] == 1  # default: last 24 h


def test_janela_trata_horario_sem_fuso_como_utc():
    inicio, fim = janela(
        datetime(2026, 1, 1, 10), datetime(2026, 1, 1, 12), timedelta(hours=1), timedelta(days=1)
    )

    assert inicio.tzinfo is UTC and fim.tzinfo is UTC
    assert fim - inicio == timedelta(hours=2)


def test_indicadores_de_disponibilidade_energia_e_alertas(cliente, atualizar):
    base = minuto_redondo(30)
    # Minute 0: running (2 readings, 10 A); minute 1: stopped (1 reading, 20 A)
    enviar(cliente, base, corrente=10, rpm=1000, temp=50)
    enviar(cliente, base + timedelta(seconds=30), corrente=10, rpm=1000, temp=52)
    enviar(cliente, base + timedelta(minutes=1), corrente=20, rpm=0, temp=54)
    # Overheating: opens on the 3rd hot reading and closes on the 3rd cool one, 3 minutes later
    for indice, temp in enumerate([90, 90, 90, 60, 60, 60]):
        enviar(cliente, base + timedelta(minutes=10 + indice), temp=temp, corrente=0, rpm=0)
    atualizar()

    corpo = cliente.get("/api/maquinas/torno-01/indicadores", params={"horas": 1}).json()

    assert corpo["leituras"] == 9
    disponibilidade = corpo["disponibilidade"]
    assert disponibilidade["minutos_janela"] == 60
    assert (disponibilidade["minutos_com_dados"], disponibilidade["minutos_operando"]) == (8, 1)
    assert disponibilidade["utilizacao_pct"] == pytest.approx(12.5)
    assert disponibilidade["cobertura_dados_pct"] == pytest.approx(13.3)
    assert corpo["temperatura_c"]["max"] == 90
    assert corpo["temperatura_c"]["p95"] == pytest.approx(90)
    # (10 A + 20 A) during one minute each = 0.5 A·h -> sqrt(3) * 380 V * 0.85 * 0.5 / 1000
    assert corpo["corrente_a"]["ampere_hora"] == pytest.approx(0.5)
    assert corpo["energia_kwh_estimada"] == pytest.approx(math.sqrt(3) * 380 * 0.85 * 0.5 / 1000, abs=1e-3)
    assert corpo["alertas"]["total"] == 1
    assert corpo["alertas"]["temperatura"] == 1
    assert corpo["alertas"]["mttr_min"] == pytest.approx(3.0)
    assert corpo["alertas"]["tempo_em_alerta_min"] == pytest.approx(3.0)


def test_indicadores_de_maquina_sem_dados_na_janela(cliente):
    enviar(cliente, datetime.now(UTC) - timedelta(days=3))

    corpo = cliente.get("/api/maquinas/torno-01/indicadores", params={"horas": 1}).json()

    assert corpo["leituras"] == 0
    assert corpo["disponibilidade"]["utilizacao_pct"] is None
    assert corpo["temperatura_c"] == {"media": None, "p95": None, "max": None}
    assert corpo["energia_kwh_estimada"] == 0
    assert corpo["alertas"]["mttr_min"] is None


def test_anomalias_detecta_pico_fora_do_padrao_da_maquina(cliente):
    base = datetime.now(UTC) - timedelta(minutes=10)
    for indice in range(40):
        ruido = 0.01 if indice % 2 else -0.01
        enviar(cliente, base + timedelta(seconds=indice), vib=0.30 + ruido, temp=50 + ruido * 10)
    # Below the 0.8 g alarm limit, but far outside this machine's usual vibration
    enviar(cliente, base + timedelta(seconds=40), vib=0.60, temp=50)

    corpo = cliente.get("/api/maquinas/torno-01/anomalias", params={"janela": 20, "z": 4}).json()

    assert corpo["total"] == 1
    anomalia = corpo["anomalias"][0]
    assert anomalia["variavel"] == "vibracao_rms_g"
    assert anomalia["valor"] == pytest.approx(0.6)
    assert anomalia["media"] == pytest.approx(0.30, abs=0.01)
    assert anomalia["z"] > 20
    assert cliente.get("/api/alertas").json() == []  # the fixed threshold never fired


def test_serie_estavel_nao_tem_anomalias_e_parametros_sao_validados(cliente):
    base = datetime.now(UTC) - timedelta(minutes=5)
    for indice in range(30):
        enviar(cliente, base + timedelta(seconds=indice), vib=0.3 + (indice % 3) * 0.01)

    assert cliente.get("/api/maquinas/torno-01/anomalias").json()["total"] == 0
    assert cliente.get("/api/maquinas/torno-01/anomalias?janela=2").status_code == 422
    assert cliente.get("/api/maquinas/nao-existe/anomalias").status_code == 404


def test_resumo_da_frota(cliente):
    agora = datetime.now(UTC)
    enviar(cliente, agora, maquina="torno-01")
    enviar(cliente, agora, maquina="fresa-02")
    enviar(cliente, agora - timedelta(hours=2), maquina="prensa-03")  # silent for 2 hours
    for _ in range(3):
        enviar(cliente, agora, maquina="torno-01", temp=95)

    resumo = cliente.get("/api/resumo").json()

    assert resumo["maquinas"] == 3
    assert resumo["online"] == 3
    assert resumo["silenciosas"] == 1
    assert resumo["alertas_abertos"] == 1
    assert resumo["leituras_1h"] == 5
    assert resumo["leituras_por_minuto"] == pytest.approx(1.0)


def test_exportacao_csv_em_streaming(cliente):
    base = minuto_redondo(15)
    for indice in range(5):
        enviar(cliente, base + timedelta(minutes=indice), temp=40 + indice)
    enviar(cliente, base - timedelta(days=2), temp=99)  # outside the default 24 h window
    enviar(cliente, base, maquina="fresa-02")  # another machine

    resposta = cliente.get("/api/maquinas/torno-01/leituras.csv")
    linhas = list(csv.DictReader(io.StringIO(resposta.text)))

    assert resposta.status_code == 200
    assert resposta.headers["content-type"].startswith("text/csv")
    assert resposta.headers["content-disposition"].startswith('attachment; filename="leituras_torno-01_')
    assert [float(linha["temperatura_c"]) for linha in linhas] == [40, 41, 42, 43, 44]
    assert list(linhas[0]) == ["tempo", "maquina_id", "temperatura_c", "vibracao_rms_g", "corrente_a", "rpm"]


def test_exportacao_csv_com_janela_explicita_e_erros(cliente):
    base = minuto_redondo(15)
    for indice in range(5):
        enviar(cliente, base + timedelta(minutes=indice))
    params = {
        "inicio": (base + timedelta(minutes=1)).isoformat(),
        "fim": (base + timedelta(minutes=3)).isoformat(),
    }

    linhas = cliente.get("/api/maquinas/torno-01/leituras.csv", params=params).text.strip().splitlines()

    assert len(linhas) == 3  # header + minutes 1 and 2 (fim is exclusive)
    assert cliente.get("/api/maquinas/nao-existe/leituras.csv").status_code == 404
    longa = {"inicio": "2025-01-01T00:00:00Z", "fim": "2025-03-01T00:00:00Z"}
    assert cliente.get("/api/maquinas/torno-01/leituras.csv", params=longa).status_code == 422


def test_retencao_remove_dados_brutos_antigos(cliente, database_url):
    antigo = datetime.now(UTC) - timedelta(days=40)
    enviar(cliente, antigo)
    enviar(cliente, datetime.now(UTC))
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO alertas (maquina_id, tipo, valor, limite, inicio, fim) VALUES "
            "('torno-01', 'vibracao', 1, 0.8, %(t)s, %(t)s), "
            "('torno-01', 'temperatura', 90, 80, now(), NULL)",
            {"t": antigo},
        )

    removidos = cliente.portal.call(cliente.app.state.repo.aplicar_retencao, 30)

    with psycopg.connect(database_url) as conn:
        leituras = conn.execute("SELECT count(*) FROM leituras").fetchone()[0]
        alertas = conn.execute("SELECT tipo FROM alertas").fetchall()
    assert leituras == 1
    assert alertas == [("temperatura",)]  # open alerts are never removed
    assert removidos["alertas"] == 1
    assert removidos.get("leituras", removidos.get("chunks_leituras")) >= 1


async def test_tarefa_de_retencao_sobrevive_a_falhas():
    chamadas = []

    class RepoFalso:
        async def aplicar_retencao(self, dias):
            chamadas.append(dias)
            if len(chamadas) == 1:
                raise RuntimeError("banco fora")
            return {"leituras": 7, "alertas": 1}

    metricas = Metricas()
    tarefa = asyncio.create_task(tarefa_retencao(RepoFalso(), metricas, 30, 0.01))
    while len(chamadas) < 3:
        await asyncio.sleep(0.01)
    tarefa.cancel()
    await asyncio.gather(tarefa, return_exceptions=True)

    assert chamadas[:3] == [30, 30, 30]
    texto = metricas.exportar().decode()
    assert 'iot_retencao_removidos_total{tabela="leituras"}' in texto


def test_alarme_de_corrente_opcional_por_maquina(cliente):
    agora = datetime.now(UTC)
    enviar(cliente, agora)
    url = "/api/maquinas/torno-01/limites"

    sem_corrente = cliente.put(url, json={"limite_temperatura_c": 80, "limite_vibracao_g": 0.8}).json()
    com_corrente = cliente.put(
        url, json={"limite_temperatura_c": 80, "limite_vibracao_g": 0.8, "limite_corrente_a": 15}
    ).json()
    mantido = cliente.put(url, json={"limite_temperatura_c": 75, "limite_vibracao_g": 0.8}).json()
    for indice in range(3):
        enviar(cliente, agora + timedelta(seconds=indice + 1), corrente=22)

    assert sem_corrente["limite_corrente_a"] is None
    assert com_corrente["limite_corrente_a"] == 15
    assert mantido["limite_corrente_a"] == 15  # omitted = unchanged
    abertos = cliente.get("/api/alertas?abertos=true").json()
    assert [(a["tipo"], a["valor"], a["limite"]) for a in abertos] == [("corrente", 22, 15)]

    desligado = cliente.put(
        url, json={"limite_temperatura_c": 75, "limite_vibracao_g": 0.8, "limite_corrente_a": None}
    ).json()
    assert desligado["limite_corrente_a"] is None


def test_metricas_prometheus(cliente):
    enviar(cliente, datetime.now(UTC))
    cliente.portal.call(cliente.app.state.ingestor.processar, "fabrica/torno-01/telemetria", b"lixo")
    cliente.portal.call(cliente.app.state.ingestor.processar, "fabrica/torno-01/status", b"online")
    for _ in range(3):
        enviar(cliente, datetime.now(UTC), temp=95)

    resposta = cliente.get("/metrics")
    texto = resposta.text

    assert resposta.status_code == 200
    assert resposta.headers["content-type"].startswith("text/plain")
    assert 'iot_mensagens_total{resultado="aceita",tipo="telemetria"} 4.0' in texto
    assert 'iot_mensagens_total{resultado="rejeitada",tipo="telemetria"} 1.0' in texto
    assert 'iot_mensagens_total{resultado="aceita",tipo="status"} 1.0' in texto
    assert 'iot_leituras_total{maquina="torno-01"} 4.0' in texto
    assert 'iot_alertas_eventos_total{evento="aberto",tipo="temperatura"} 1.0' in texto
    assert "iot_alertas_ativos 1.0" in texto
    assert "iot_banco_up 1.0" in texto
    assert "iot_processamento_segundos_count 4.0" in texto


def test_saude_informa_o_motor_de_armazenamento(cliente):
    corpo = cliente.get("/api/saude").json()

    assert corpo["armazenamento"] in {"postgresql", "timescaledb"}
    assert corpo["versao"] == "1.2.0"


def test_timescale_usa_continuous_aggregate_e_compressao(cliente, database_url):
    with psycopg.connect(database_url) as conn:
        if not conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'").fetchone():
            pytest.skip("TimescaleDB não instalado neste PostgreSQL")
        agregados = conn.execute(
            "SELECT view_name, materialized_only FROM timescaledb_information.continuous_aggregates"
        ).fetchall()
        compressao = conn.execute(
            "SELECT compression_enabled FROM timescaledb_information.hypertables "
            "WHERE hypertable_name = 'leituras'"
        ).fetchone()
        politicas = {
            linha[0]
            for linha in conn.execute("SELECT proc_name FROM timescaledb_information.jobs").fetchall()
        }

    assert ("leituras_1min", False) in agregados
    assert compressao == (True,)
    assert {"policy_refresh_continuous_aggregate", "policy_compression"} <= politicas
    assert cliente.get("/api/saude").json()["armazenamento"] == "timescaledb"
