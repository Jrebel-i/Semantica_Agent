"""Shared validation for embedding candidates and immutable build inputs."""

REVISIONS = ("model_version", "preprocessing_version", "dictionary_version")
REBUILD_KEYS = ("model", "dim", *REVISIONS)


def validate_embedding(params: dict, *, pg: bool) -> None:
    maximum = 16000 if pg else 32768
    if type(params.get("dim")) is not int or not 1 <= params["dim"] <= maximum:
        raise ValueError(f"向量维度必须是 1 至 {maximum} 的整数")
    if type(params.get("batch_size")) is not int or params["batch_size"] <= 0:
        raise ValueError("batch_size 必须是正整数")
    if set(params) - {*REBUILD_KEYS, "batch_size"}:
        raise ValueError("不支持的向量服务参数，请通过凭据字段保存密钥")
    for key in ("model", *REVISIONS):
        if key in params or key == "model" or (pg and key == "model_version"):
            value = params.get(key)
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                raise ValueError(f"{key} 必须为非空字符串")


def embedding_config(params: dict, versions: dict[str, int], *, pg: bool) -> dict:
    """Exact configuration pinned by S07 and checked again when opening the store."""
    validate_embedding(params, pg=pg)
    model, dim, batch = (params[key] for key in ("model", "dim", "batch_size"))
    extra = {key: params[key] for key in REVISIONS if key in params}
    if pg:
        extra.setdefault("preprocessing_version", "utf8-v1")
        extra.update(
            tokenizer_version="mixed-v2",
            card_version="card-v1",
        )
        if "dictionary_version" in extra:
            extra["tokenizer_version"] += ":" + extra["dictionary_version"]
    return {
        **extra,
        "backend": "postgresql" if pg else "remote",
        "model": model,
        "dim": dim,
        "batch_size": min(batch, 64),
        "services": versions,
    }
