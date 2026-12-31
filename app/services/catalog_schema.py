"""Offline catalog preflight, deliberately independent of application credentials."""

import argparse
import json
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")]
Label = Annotated[str, StringConstraints(min_length=1, max_length=160, pattern=r"^[^\x00-\x1f]+$")]
Metric = Literal["up", "request_rate", "latency_p95", "error_rate", "cpu", "memory"]
Expression = Annotated[str, StringConstraints(min_length=1, max_length=4096, pattern=r"^[^\x00]+$")]


class Availability(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    counter: str = Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_]{0,127}$")
    status_label: str = Field(default="status", pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,63}$")
    target_percent: float = Field(default=99.9, ge=90, le=99.999)
    minimum_requests: int = Field(default=1000, ge=1, le=1000000000)


class SLO(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    target_percent: float = Field(default=99.0, ge=50, le=99.999)
    deadline_seconds: int = Field(default=300, ge=1, le=86400)
    minimum_samples: int = Field(default=20, ge=1, le=1000000)
    availability: Availability | None = None


class Entry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    display_name: Label | None = None
    owner: Label | None = None
    prometheus_job: Identifier | None = None
    aliases: list[Label] = Field(default_factory=list, max_length=50)
    depends_on: list[Identifier] = Field(default_factory=list, max_length=64)
    slo: SLO | None = None
    components: list[Label] = Field(default_factory=list, max_length=32)
    alert_rules: list[Label] = Field(default_factory=list, max_length=64)
    runbook: list[Expression] = Field(default_factory=list, max_length=20)
    metrics: dict[Metric, Expression] = Field(default_factory=dict)
    cls: dict[str, str] = Field(default_factory=dict)
    remediation: dict = Field(default_factory=dict)


class Catalog(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    services: dict[Identifier, Entry] = Field(max_length=500)

    @model_validator(mode="after")
    def check_links(self) -> Self:
        claims = {}
        for name, entry in self.services.items():
            for alias in (name, entry.prometheus_job or name, *entry.aliases):
                if claims.setdefault(alias.casefold(), name) != name:
                    raise ValueError(f"{name} 存在跨服务重名的标识、别名或监控作业")
            if name in entry.depends_on or set(entry.depends_on).difference(self.services):
                raise ValueError(f"{name} 依赖自身或未登记的服务")
            if len(entry.depends_on) != len(set(entry.depends_on)):
                raise ValueError(f"{name} 重复登记依赖")
            if entry.cls and not (entry.cls.get("region") and entry.cls.get("topic_id")):
                raise ValueError(f"{name} 日志映射缺少 region 或 topic_id")
        return self


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("目录中有重复 JSON 键")
    return obj


def load_catalog(path: Path) -> dict:
    with path.open("rb") as source:
        data = source.read(2_097_153)
    if len(data) > 2_097_152:
        raise ValueError("目录超过 2 MiB")
    raw = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique)
    # Preserve the absence of optional keys in the existing MCP and worker contract.
    return Catalog.model_validate(raw).model_dump(exclude_unset=True, exclude_none=True)["services"]


def main():
    parser = argparse.ArgumentParser(description="本地检查服务目录，不连接监控或修改部署")
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    try:
        services = load_catalog(args.path)
    except ValidationError as exc:
        for error in exc.errors(include_input=False, include_url=False):
            print(".".join(map(str, error["loc"])), error["msg"])
        return 1
    except (ValueError, OSError, RecursionError):
        print("无法读取目录，请检查文件权限、大小、JSON 格式或重复字段")
        return 1
    print(f"目录结构检查通过，共 {len(services)} 个服务")
    for name, entry in services.items():
        missing = [
            field
            for field in ("owner", "runbook", "metrics", "cls", "alert_rules")
            if not entry.get(field)
        ]
        if missing:
            print(f"{name} 尚未配置 {', '.join(missing)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
