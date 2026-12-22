import pytest

from plataforma.config import Config, ler_bool


@pytest.mark.parametrize("texto", ["true", "TRUE", "1", "yes", "on", " sim "])
def test_valores_verdadeiros(texto):
    assert ler_bool(texto, padrao=False) is True


@pytest.mark.parametrize("texto", ["false", "False", "0", "no", "off", "nao"])
def test_valores_falsos(texto):
    assert ler_bool(texto, padrao=True) is False


@pytest.mark.parametrize("texto", [None, "", "   "])
def test_vazio_usa_o_padrao(texto):
    assert ler_bool(texto, padrao=True) is True
    assert ler_bool(texto, padrao=False) is False


def test_valor_desconhecido_falha_em_vez_de_desligar_em_silencio():
    with pytest.raises(ValueError, match="ture"):
        ler_bool("ture", padrao=True)


def test_config_padrao_sem_variaveis(monkeypatch):
    for nome in ("DATABASE_URL", "MQTT_HOST", "MQTT_PORT", "MQTT_ATIVO", "MQTT_CLIENT_ID"):
        monkeypatch.delenv(nome, raising=False)

    assert Config.do_ambiente() == Config()


def test_config_le_o_ambiente(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@banco:5432/x")
    monkeypatch.setenv("MQTT_HOST", "broker")
    monkeypatch.setenv("MQTT_PORT", "8883")
    monkeypatch.setenv("MQTT_ATIVO", "False")
    monkeypatch.setenv("MQTT_CLIENT_ID", "ingestor-2")

    config = Config.do_ambiente()

    assert config == Config("postgresql://u:p@banco:5432/x", "broker", 8883, False, "ingestor-2")
