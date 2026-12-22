"""Ingestor rules with in-memory fakes (no database or broker)."""

import json

import pytest

from plataforma.alertas import AvaliadorAlertas
from plataforma.ingestao import Ingestor


class RepoFalso:
    def __init__(self, maquinas_conhecidas=("torno-01",), falhar=False, limite_corrente=None):
        self.conhecidas = set(maquinas_conhecidas)
        self.falhar = falhar
        self.limite_corrente = limite_corrente
        self.online: dict[str, bool] = {}
        self.leituras = []
        self.eventos = []

    async def definir_online(self, maquina, online):
        if maquina not in self.conhecidas:
            return False
        self.online[maquina] = online
        return True

    async def registrar(self, leitura):
        if self.falhar:
            raise ConnectionError("banco caiu")
        self.leituras.append(leitura)
        return {
            "id": leitura.maquina,
            "limite_temperatura_c": 80.0,
            "limite_vibracao_g": 0.8,
            "limite_corrente_a": self.limite_corrente,
        }

    async def registrar_evento(self, evento, quando):
        self.eventos.append(evento)


class HubFalso:
    def __init__(self):
        self.enviados = []

    async def enviar(self, evento):
        self.enviados.append(evento)


def leitura(maquina="torno-01", **extra):
    return json.dumps({"maquina": maquina, "vibracao_rms_g": 0.3, "corrente_a": 6.0, **extra}).encode()


@pytest.fixture()
def ingestor():
    return Ingestor(RepoFalso(), HubFalso(), AvaliadorAlertas(leituras_para_mudar=2))


async def test_status_de_maquina_conhecida_vai_para_o_painel(ingestor):
    await ingestor.processar("fabrica/torno-01/status", b"OFFLINE\n")

    assert ingestor.repo.online == {"torno-01": False}
    assert ingestor.hub.enviados == [{"tipo": "status", "maquina": "torno-01", "online": False}]


async def test_status_antes_da_primeira_leitura_nao_e_anunciado(ingestor):
    await ingestor.processar("fabrica/fresa-02/status", b"online")

    assert ingestor.hub.enviados == []
    assert ingestor.rejeitadas == 0


@pytest.mark.parametrize("payload", [b"ligado", b"", b"\xff\xfe"])
async def test_status_desconhecido_e_rejeitado(ingestor, payload):
    await ingestor.processar("fabrica/torno-01/status", payload)

    assert ingestor.rejeitadas == 1
    assert ingestor.repo.online == {}


@pytest.mark.parametrize("topico", ["fabrica/Torno 01/status", "fabrica/x/telemetria", "fabrica/-a/status"])
async def test_id_invalido_no_topico_e_rejeitado(ingestor, topico):
    await ingestor.processar(topico, b"online")

    assert ingestor.rejeitadas == 1
    assert ingestor.hub.enviados == []


@pytest.mark.parametrize(
    "topico", ["fabrica/torno-01/comando", "outra/torno-01/telemetria", "fabrica/torno-01", "fabrica/a/b/c"]
)
async def test_topicos_que_nao_sao_da_plataforma_sao_ignorados(ingestor, topico):
    await ingestor.processar(topico, leitura())

    assert (ingestor.recebidas, ingestor.rejeitadas) == (0, 0)


async def test_leitura_valida_e_gravada_e_transmitida(ingestor):
    await ingestor.processar("fabrica/torno-01/telemetria", leitura(temperatura_c=50))

    assert ingestor.recebidas == 1
    assert ingestor.hub.enviados[0]["tipo"] == "leitura"
    assert ingestor.hub.enviados[0]["ts"].endswith("+00:00")


async def test_alerta_e_gravado_e_transmitido(ingestor):
    for _ in range(2):
        await ingestor.processar("fabrica/torno-01/telemetria", leitura(temperatura_c=95))

    assert len(ingestor.repo.eventos) == 1
    assert ingestor.hub.enviados[-1] | {"valor": None} == {
        "tipo": "alerta",
        "maquina": "torno-01",
        "alerta": "temperatura",
        "aberto": True,
        "valor": None,
        "limite": 80.0,
    }


async def test_erro_no_banco_nao_derruba_a_ingestao():
    ingestor = Ingestor(RepoFalso(falhar=True), HubFalso())

    await ingestor.processar_seguro("fabrica/torno-01/telemetria", leitura())
    ingestor.repo.falhar = False
    await ingestor.processar_seguro("fabrica/torno-01/telemetria", leitura())

    assert ingestor.erros == 1
    assert len(ingestor.repo.leituras) == 1


async def test_processar_propaga_o_erro_para_quem_quiser_tratar():
    ingestor = Ingestor(RepoFalso(falhar=True), HubFalso())

    with pytest.raises(ConnectionError):
        await ingestor.processar("fabrica/torno-01/telemetria", leitura())


async def test_alarme_de_corrente_so_avalia_com_limite_definido():
    sem_limite = Ingestor(RepoFalso(), HubFalso(), AvaliadorAlertas(leituras_para_mudar=2))
    com_limite = Ingestor(RepoFalso(limite_corrente=10), HubFalso(), AvaliadorAlertas(leituras_para_mudar=2))

    for ingestor in (sem_limite, com_limite):
        for _ in range(2):
            await ingestor.processar("fabrica/torno-01/telemetria", leitura(corrente_a=25.0))

    assert sem_limite.repo.eventos == []
    assert [(e.tipo.value, e.abriu, e.limite) for e in com_limite.repo.eventos] == [("corrente", True, 10)]


async def test_metricas_contam_resultados_e_erros():
    ingestor = Ingestor(RepoFalso(falhar=True), HubFalso())

    await ingestor.processar_seguro("fabrica/torno-01/telemetria", leitura())
    await ingestor.processar("fabrica/torno-01/telemetria", b"{}")
    await ingestor.processar("fabrica/Torno 01/status", b"online")

    texto = ingestor.metricas.exportar().decode()
    assert 'iot_mensagens_total{resultado="erro",tipo="telemetria"} 1.0' in texto
    assert 'iot_mensagens_total{resultado="rejeitada",tipo="telemetria"} 1.0' in texto
    assert 'iot_mensagens_total{resultado="rejeitada",tipo="status"} 1.0' in texto
