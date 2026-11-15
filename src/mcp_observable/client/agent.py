import asyncio
import json
import os
import time
from dataclasses import dataclass, field, asdict

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from opentelemetry import propagate, trace, metrics

from mcp_observable.observability.telemetry import (
    setup_telemetry,
)



setup_telemetry("agent")

tracer = trace.get_tracer("agent")
meter = metrics.get_meter("agent")

tokens_counter = meter.create_counter(
    "llm_tokens",
    description="Tokens consumidos por el LLM",
)

cost_counter = meter.create_counter(
    "llm_cost_usd",
    description="Coste estimado en USD",
)

llm_latency = meter.create_histogram(
    "llm_call_duration",
    unit="ms",
    description="Duración de llamadas al LLM",
)

OLLAMA = os.getenv("OLLAMA_URL", "http://localhost:11434")
MODEL = os.getenv("OLLAMA_MODEL", "llama3.1")
MCP_URL = os.getenv("MCP_URL", "http://localhost:8000/mcp")

# Precio de referencia en USD por millón de tokens, como si fuera un proveedor cloud
PRICE_IN, PRICE_OUT = 3.0, 15.0

SYSTEM = (
    "Eres un analista de datos de una tienda online. "
    "Usa siempre las herramientas disponibles para responder con datos reales y no inventes cifras."
)

@dataclass
class ToolCallRecord:
    name: str
    arguments: dict
    result: str
    is_error: bool

@dataclass
class RunResult:
    answer: str = ""
    tools_called: list[str] = field(default_factory=list)
    tool_call_records: list[ToolCallRecord] = field(
        default_factory=list
    )
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    seconds: float = 0.0


async def chat(
    http: httpx2.AsyncClient,
    messages: list,
    tools: list,
    result: RunResult,
) -> dict:

    with tracer.start_as_current_span("llm.call") as span:
        start = time.perf_counter()
        try:
            response = await http.post(
                f"{OLLAMA}/api/chat",
                json={
                    "model": MODEL,
                    "messages": messages,
                    "tools": tools,
                    "stream": False,
                },
            )

            response.raise_for_status()
            data = response.json()

            # Tokens reportados por Ollama
            tokens_in = data.get("prompt_eval_count", 0)
            tokens_out = data.get("eval_count", 0)

            # Coste simulado de proveedor cloud
            estimated_cost = (
                    tokens_in / 1_000_000 * PRICE_IN
                    + tokens_out / 1_000_000 * PRICE_OUT
            )

            # Métricas de consumo
            tokens_counter.add(
                tokens_in,
                {"model": MODEL, "type": "input"},
            )

            tokens_counter.add(
                tokens_out,
                {"model": MODEL, "type": "output"},
            )

            cost_counter.add(
                estimated_cost,
                {"model": MODEL},
            )

            # Acumulamos estadísticas de la ejecución
            result.tokens_in += tokens_in
            result.tokens_out += tokens_out
            result.cost_usd += estimated_cost

            # Atributos del span
            span.set_attribute("llm.model", MODEL)
            span.set_attribute("llm.tokens.input", tokens_in)
            span.set_attribute("llm.tokens.output", tokens_out)
            span.set_attribute("llm.cost_usd", estimated_cost)

            return data["message"]
        finally:
            duration_ms = (time.perf_counter() - start) * 1000

            llm_latency.record(
                duration_ms,
                {"model": MODEL},
            )


async def run(question: str) -> RunResult:
    result = RunResult()
    start = time.perf_counter()

    # Span raíz de toda la ejecución del agente
    with tracer.start_as_current_span("agent.run") as span:

        # Propagamos el contexto activo al servidor MCP
        headers: dict[str, str] = {}
        propagate.inject(headers)

        async with (
            httpx2.AsyncClient(timeout=120) as http,
            httpx2.AsyncClient(
                headers=headers,
                timeout=httpx2.Timeout(30.0, read=300.0),
            ) as mcp_http,
            streamable_http_client(
                MCP_URL,
                http_client=mcp_http,
            ) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            listed = await session.list_tools()
            tools = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description or "",
                        "parameters": t.input_schema,
                    },
                }
                for t in listed.tools
            ]
            messages = [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": question},
            ]
            for _ in range(6):
                msg = await chat(http, messages, tools, result)
                messages.append(msg)
                tool_calls = msg.get("tool_calls") or []
                if not tool_calls:
                    result.answer = msg.get("content", "")
                    break
                for call in tool_calls:
                    fn = call["function"]
                    result.tools_called.append(fn["name"])
                    res = await session.call_tool(fn["name"], fn["arguments"])
                    text = "".join(b.text for b in res.content if b.type == "text")


                    record = ToolCallRecord(
                        name=fn["name"],
                        arguments=dict(fn["arguments"]),
                        result=text,
                        is_error=res.is_error,
                    )
                    result.tool_call_records.append(record)
                    messages.append({"role": "tool", "tool_name": fn["name"], "content": text})
            else:
                result.answer = "Límite de iteraciones alcanzado"

    result.seconds = time.perf_counter() - start
    return result

def main():
    r = asyncio.run(run("¿Cuáles son los 3 productos que más facturan?"))
    print(r.answer)
    print(
        f"herramientas={r.tools_called} tokens={r.tokens_in}+{r.tokens_out} "
        f"coste=${r.cost_usd:.5f} tiempo={r.seconds:.1f}s"
    )
    for call in r.tool_call_records:
        print(json.dumps(asdict(call), indent=4))
    """
    r = asyncio.run(run("Muéstrame el resumen del cliente con id 9999"))
    print(r.answer)
    """

if __name__ == "__main__":
    main()
