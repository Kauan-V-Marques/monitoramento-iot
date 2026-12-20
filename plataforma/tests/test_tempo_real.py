from plataforma.tempo_real import Hub


class WebSocketFalso:
    """Imita o WebSocket do FastAPI: guarda o que recebeu ou falha se a aba fechou."""

    def __init__(self, fechado: bool = False, ao_enviar=None):
        self.fechado = fechado
        self.ao_enviar = ao_enviar
        self.recebidos: list[str] = []

    async def accept(self) -> None:
        pass

    async def send_text(self, texto: str) -> None:
        if self.ao_enviar:
            await self.ao_enviar()
        if self.fechado:
            raise RuntimeError("conexão fechada")
        self.recebidos.append(texto)


async def test_envia_para_todos_os_paineis():
    hub = Hub()
    a, b = WebSocketFalso(), WebSocketFalso()
    await hub.conectar(a)
    await hub.conectar(b)

    await hub.enviar({"tipo": "status", "maquina": "torno-01", "online": True})

    assert hub.conectados == 2
    assert a.recebidos == b.recebidos == ['{"tipo": "status", "maquina": "torno-01", "online": true}']


async def test_painel_que_fechou_sai_da_lista():
    hub = Hub()
    vivo, fechado = WebSocketFalso(), WebSocketFalso(fechado=True)
    await hub.conectar(vivo)
    await hub.conectar(fechado)

    await hub.enviar({"tipo": "leitura"})

    assert hub.conectados == 1
    assert len(vivo.recebidos) == 1


async def test_painel_saindo_durante_o_envio_nao_derruba_outro():
    hub = Hub()
    vivos = [WebSocketFalso() for _ in range(5)]
    for ws in vivos:
        await hub.conectar(ws)

    # Outro painel fecha a aba (sai do conjunto) enquanto o envio ainda está em andamento
    saiu: list[WebSocketFalso] = []

    async def outro_painel_sai():
        ordem = list(hub._clientes)
        anterior = ordem[ordem.index(fechado) - 1]
        hub.desconectar(anterior)
        saiu.append(anterior)

    # Garante que o painel fechado não é o primeiro do conjunto, para existir um "anterior"
    while True:
        fechado = WebSocketFalso(fechado=True, ao_enviar=outro_painel_sai)
        await hub.conectar(fechado)
        if list(hub._clientes).index(fechado) > 0:
            break
        hub.desconectar(fechado)

    await hub.enviar({"tipo": "leitura"})

    # Só o painel fechado é removido; os demais continuam conectados
    assert fechado not in hub._clientes
    assert set(hub._clientes) == set(vivos) - set(saiu)


async def test_sem_paineis_nao_faz_nada():
    hub = Hub()
    await hub.enviar({"tipo": "leitura"})
    assert hub.conectados == 0
