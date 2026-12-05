"""Configuración HTTP del cliente de Gemini (sin red: construir el cliente no llama a la API)."""

from pipeline.llm import GeminiClient


def test_requests_have_a_timeout():
    # Sin timeout, un request colgado bloqueó la corrida hasta timeout-minutes.
    http_options = GeminiClient("k", "summary-model", "judge-model")._client._api_client._http_options
    assert http_options.timeout == 60_000  # ms, por intento
    assert http_options.retry_options.attempts == 6
