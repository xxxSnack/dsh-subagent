"""Load one model catalog for MCP validation, discovery and Harness patches."""
import json
import re
from pathlib import Path


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复的配置字段或 ID: {key}")
        result[key] = value
    return result


def _enabled(key, entry):
    if not re.fullmatch(r"[\w./:@+-]+", key) or not isinstance(entry, dict):
        raise ValueError(f"无效的供应商或模型: {key}")
    enabled = entry.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"{key}.enabled 必须为布尔值")
    return enabled


class ModelCatalog:
    def __init__(self, path: Path):
        try:
            self._load(json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique))
        except (OSError, KeyError, ValueError, TypeError, AttributeError) as exc:
            raise ValueError(f"模型配置 {path} 无效: {exc}") from exc

    def _load(self, data):
        self.models = {}
        self.providers = {}
        for provider, config in data["providers"].items():
            if not _enabled(provider, config):
                continue
            connection = {k: config[k] for k in ("apiKeyEnv", "api", "baseURL") if k in config}
            if "apiKey" in config or not re.fullmatch(r"[A-Za-z_]\w*", connection["apiKeyEnv"]):
                raise ValueError(f"{provider} 请仅指定 apiKeyEnv 环境变量名")
            definitions = []
            for model, spec in config["models"].items():
                if not _enabled(model, spec):
                    continue
                efforts = spec["reasoningEfforts"]
                if (not isinstance(efforts, list) or not efforts
                        or not all(isinstance(e, str) and re.fullmatch(r"[a-z][a-z0-9_-]*", e) for e in efforts)
                        or len(set(efforts)) != len(efforts)):
                    raise ValueError(f"{provider}/{model} reasoningEfforts 必须是非空且无重复的等级列表")
                default = spec.get("defaultEffort", efforts[0])
                if default not in efforts:
                    raise ValueError(f"{provider}/{model} defaultEffort 必须属于 reasoningEfforts")
                for key in ("contextWindow", "maxTokens"):
                    if type(spec[key]) is not int or spec[key] <= 0:
                        raise ValueError(f"{provider}/{model} {key} 必须为正整数")
                self.models[provider, model] = dict(provider=provider, model=model,
                                                    reasoning_efforts=efforts, default_effort=default)
                definitions.append(dict(id=model, name=spec.get("name", model),
                                        contextWindow=spec["contextWindow"], maxTokens=spec["maxTokens"],
                                        input=spec["input"], reasoningEfforts={e: e for e in efforts}))
            if definitions:
                self.providers[provider] = dict(connection, models=definitions)
        self.default = (data["default"]["provider"], data["default"]["model"])
        if self.default not in self.models:
            raise ValueError("default 必须指向已启用的供应商和模型")
        self.efforts = sorted({e for item in self.models.values() for e in item["reasoning_efforts"]})
        self.guide = "; ".join(
            f"{p}/{m} ({', '.join(item['reasoning_efforts'])}, default={item['default_effort']})"
            for (p, m), item in self.models.items()
        )

    def resolve(self, provider=None, model=None, effort=None, previous=None):
        if previous is not None:
            if ((provider is not None and provider != previous.provider)
                    or (model is not None and model != previous.model)):
                raise ValueError("续跑不能切换 provider/model，请省略 session_id 新建会话。")
            provider, model = previous.provider, previous.model
            if effort is None:
                effort = previous.reasoning_effort
        elif provider is None and model is None:
            provider, model = self.default
        matches = [pair for pair in self.models
                   if (provider is None or pair[0] == provider) and (model is None or pair[1] == model)]
        if len(matches) != 1:
            raise ValueError("请指定唯一且已启用的 provider 和 model。可用组合: " + self.guide)
        provider, model = matches[0]
        item = self.models[provider, model]
        if effort is None:
            effort = item["default_effort"]
        if effort not in item["reasoning_efforts"]:
            raise ValueError(f"{provider}/{model} reasoning_effort 仅允许 {item['reasoning_efforts']}")
        return provider, model, effort

    def describe(self):
        p, m = self.default
        return {"default": {"provider": p, "model": m}, "models": list(self.models.values())}

    def patch(self):
        p, m, effort = self.resolve()
        return [
            {"id": "credentials", "name": "@deepseek-ai/dsh-credentials-local", "disabled": False},
            {"id": "agent-default-model", "name": "@deepseek-ai/dsh-agent-default-model",
             "config": {"provider": p, "model": m, "reasoningEffort": effort}},
            {"id": "llm-pi-ai", "name": "@deepseek-ai/dsh-llm-pi-ai",
             "config": {"providers": self.providers}},
        ]
