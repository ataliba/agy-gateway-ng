"""Catálogo de modelos do gateway: models.yaml x o que o `agy models` da conta aceita.

O catálogo do agy depende do plano Google AI da conta (Pro pago direto x Pro via
parceiro/bundle/trial) e muda do lado do servidor. Funções puras; o estado
(registro ativo, descoberta periódica) fica em main.py.
"""
import logging
import re

logger = logging.getLogger("agy-gateway")

_ANSI = re.compile(r'\x1b\[[0-9;]*[a-zA-Z]')
_MODEL_ID = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_SUBSCRIPTION_ALIASES = {"pro": "pro", "trial": "trial", "partner": "trial", "parceiro": "trial"}


def normalize_subscription(value: str | None) -> str | None:
    """AGY_SUBSCRIPTION: `pro` = Pro pago direto; `trial` (ou `partner`) = Pro via
    parceiro/bundle/trial. Vazio = não informado. Valor desconhecido é ignorado."""
    raw = (value or "").strip().lower()
    if not raw:
        return None
    sub = _SUBSCRIPTION_ALIASES.get(raw)
    if sub is None:
        logger.warning("AGY_SUBSCRIPTION=%r desconhecido (use pro|trial|partner); ignorado", value)
    return sub


def filter_by_subscription(registry: dict, subscription: str | None) -> dict:
    """Entradas do models.yaml com `tiers: [...]` só valem nesses planos; sem
    `tiers` valem em qualquer um. Sem plano informado, vale tudo."""
    if subscription is None:
        return dict(registry)
    return {
        alias: cfg for alias, cfg in registry.items()
        if not cfg.get("tiers") or subscription in cfg["tiers"]
    }


def pro_only_models(registry: dict) -> set[str]:
    """Modelos reais marcados só pro plano Pro (têm `tiers` sem `trial`)."""
    return {
        cfg["model"] for cfg in registry.values()
        if cfg.get("tiers") and "trial" not in cfg["tiers"]
    }


def parse_agy_models(output: str) -> list[str]:
    """Saída do `agy models`: uma linha `id<TAB>nome` por modelo, depois de um
    cabeçalho tipo `Fetching available models...` (sem tab, ignorado)."""
    ids: list[str] = []
    for line in _ANSI.sub("", output).splitlines():
        if "\t" not in line:
            continue
        model_id = line.split("\t", 1)[0].strip()
        if _MODEL_ID.match(model_id) and model_id not in ids:
            ids.append(model_id)
    return ids


def merge_registry(file_registry: dict, discovered: list[str]) -> dict:
    """Registro ativo a partir do que o agy aceita: aliases do models.yaml cujo
    modelo foi descoberto + `agy-<id>` pra cada modelo descoberto sem alias.
    `tiers` não filtra aqui — o `agy models` da conta é a fonte da verdade."""
    available = set(discovered)
    merged = {
        alias: cfg for alias, cfg in file_registry.items() if cfg.get("model") in available
    }
    covered = {cfg["model"] for cfg in merged.values()}
    for model_id in discovered:
        if model_id not in covered:
            merged[f"agy-{model_id}"] = {"model": model_id}
    return merged
