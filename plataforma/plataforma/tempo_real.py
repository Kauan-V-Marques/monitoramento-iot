"""Distribui os eventos para todos os navegadores conectados por WebSocket."""

import asyncio
import json

from fastapi import WebSocket


class Hub:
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
        # Copia antes do await: se um painel conectar ou sair durante o envio, o conjunto
        # muda e o zip abaixo poderia desconectar o cliente errado
        clientes = list(self._clientes)
        resultados = await asyncio.gather(*(ws.send_text(texto) for ws in clientes), return_exceptions=True)
        # Quem fechou a aba sai da lista
        for ws, resultado in zip(clientes, resultados, strict=True):
            if isinstance(resultado, Exception):
                self.desconectar(ws)
