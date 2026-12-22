"""Cada sessão de testes cria um banco próprio e o apaga no final.

Servidor: TEST_DATABASE_URL (padrão postgresql://iot:iot@localhost:5432/iot).
"""

import asyncio
import os
import sys
import time
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from plataforma.app import criar_app

# O psycopg assíncrono não funciona com o loop padrão do Windows (Proactor)
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

SERVIDOR = os.environ.get("TEST_DATABASE_URL", "postgresql://iot:iot@localhost:5432/iot")


@pytest.fixture(scope="session")
def database_url():
    nome = f"iot_teste_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(SERVIDOR, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {nome}")
    base, _, _ = SERVIDOR.rpartition("/")
    yield f"{base}/{nome}"
    with psycopg.connect(SERVIDOR, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {nome} WITH (FORCE)")


def atualizar_agregado(database_url: str) -> None:
    """No TimescaleDB, recalcula o continuous aggregate a partir dos dados brutos.

    A política de atualização roda a cada minuto em segundo plano; nos testes os dados são
    inseridos e consultados em milissegundos (e apagados com TRUNCATE entre um teste e outro),
    então o agregado é atualizado explicitamente para o resultado não depender do relógio.
    No PostgreSQL puro ``leituras_1min`` é uma view comum e não há nada a fazer.
    """
    with psycopg.connect(database_url, autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'").fetchone():
            return
        # The background policy may be refreshing at the same moment: wait for it and retry
        for tentativa in range(40):
            try:
                conn.execute("CALL refresh_continuous_aggregate('leituras_1min', NULL, NULL)")
                return
            except psycopg.errors.LockNotAvailable:
                if tentativa == 39:
                    raise
                time.sleep(0.25)


@pytest.fixture()
def cliente(database_url, monkeypatch):
    """App completo sem conectar ao broker: as mensagens entram por app.state.ingestor.processar."""
    monkeypatch.setenv("RETENCAO_DIAS", "0")  # a tarefa de retenção é testada à parte
    app = criar_app(database_url=database_url, mqtt_ativo=False)
    with TestClient(app) as cliente:
        with psycopg.connect(database_url, autocommit=True) as conn:
            conn.execute("TRUNCATE alertas, leituras, maquinas RESTART IDENTITY CASCADE")
        atualizar_agregado(database_url)
        app.state.ingestor.avaliador._estados.clear()
        yield cliente


@pytest.fixture()
def atualizar(database_url):
    """Chame depois de inserir leituras e antes de consultar o agregado de 1 minuto."""
    return lambda: atualizar_agregado(database_url)
