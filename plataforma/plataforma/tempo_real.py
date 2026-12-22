"""Fan out events to every browser connected over WebSocket."""

import asyncio
import json

from fastapi import WebSocket


class Hub:
    """Set of connected dashboards; a client whose send fails is dropped."""

    def __init__(self) -> None:
        self._clientes: set[WebSocket] = set()

    async def conectar(self, ws: WebSocket) -> None:
        await ws.accept()
        self._clientes.add(ws)

    def desconectar(self, ws: WebSocket) -> None:
        self._clientes.discard(ws)

    @property
    def conectados(self) -> int:
        return len(self._clientes)

    async def enviar(self, evento: dict) -> None:
        if not self._clientes:
            return
        texto = json.dumps(evento, default=str)
        # Snapshot before awaiting: if a dashboard connects or leaves mid-broadcast the set
        # changes, and the zip below could otherwise disconnect the wrong client
        clientes = list(self._clientes)
        resultados = await asyncio.gather(*(ws.send_text(texto) for ws in clientes), return_exceptions=True)
        # Clients that closed the tab are removed
        for ws, resultado in zip(clientes, resultados, strict=True):
            if isinstance(resultado, Exception):
                self.desconectar(ws)
