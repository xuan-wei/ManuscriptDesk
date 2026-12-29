"""Only adapters registered in code can handle credentials; settings select names, not classes."""

import os
from dataclasses import dataclass

from .editorial_manager_tracker import EditorialManagerTracker
from .playwright_trackers import PlaywrightEditorialManager, PlaywrightScholarOne
from .provider_origins import get_provider_origin
from .scholarone_tracker import ScholarOneTracker

ENGINES = {"selenium": "Selenium", "playwright": "Playwright"}
MAX_WORKERS = 12
MAX_PARALLEL = 6
DEFAULT_PARALLEL = 3
MAX_GAP = 60


@dataclass(frozen=True)
class Provider:
    adapters: dict[str, type]
    default: str = ""
    parallel: int = 1
    gap: int = 0


PROVIDERS = {
    "scholarone": Provider(
        {"selenium": ScholarOneTracker, "playwright": PlaywrightScholarOne}, "selenium", parallel=6, gap=4
    ),
    "editorial_manager": Provider(
        {"selenium": EditorialManagerTracker, "playwright": PlaywrightEditorialManager}, "playwright", parallel=6
    ),
}


def environment_engine():
    engine = os.getenv("MANUSCRIPT_DESK_BROWSER_ENGINE", "playwright").strip().lower()
    if engine not in ENGINES:
        raise ValueError("unsupported browser engine")
    return engine


def validate_choice(provider, choice):
    if (
        provider not in PROVIDERS
        or not isinstance(choice, str)
        or (choice and choice not in PROVIDERS[provider].adapters)
    ):
        raise ValueError("unsupported provider or engine")
    return choice


def browser_policy(saved):
    """Expand sparse database defaults. An empty engine means inherit, not a retry fallback."""
    default = saved.get("default", environment_engine())
    if not isinstance(default, str) or default not in ENGINES:
        raise ValueError("unsupported default engine")
    total = saved.get("total", MAX_WORKERS)
    if type(total) is not int or not 1 <= total <= MAX_WORKERS:
        raise ValueError("invalid worker limit")
    policies = {}
    for key, spec in PROVIDERS.items():
        origin = get_provider_origin(key)
        row = saved.get("providers", {}).get(key, {})
        choice = validate_choice(key, row.get("engine", spec.default))
        parallel = row.get("parallel", spec.parallel)
        gap = row.get("gap", spec.gap)
        if type(parallel) is not int or not 1 <= parallel <= MAX_PARALLEL:
            raise ValueError("invalid provider capacity")
        initial = row.get("default_parallel", min(DEFAULT_PARALLEL, parallel))
        if type(initial) is not int or not 1 <= initial <= parallel:
            raise ValueError("invalid provider default")
        if type(gap) is not int or not 0 <= gap <= MAX_GAP:
            raise ValueError("invalid provider gap")
        effective = choice or default
        if effective not in spec.adapters:
            if len(spec.adapters) != 1:
                raise ValueError("unsupported inherited engine")
            effective = next(iter(spec.adapters))
        policies[key] = dict(
            name=origin.display_name,
            domain=origin.allowed_domain,
            supported=list(spec.adapters),
            engine=choice,
            effective=effective,
            parallel=parallel,
            default_parallel=initial,
            gap=gap,
        )
    return {"default": default, "providers": policies, "total": total}


def resolve_engine(config, policy):
    provider = config["provider"]
    return validate_choice(provider, config.get("browser_engine", "")) or policy["providers"][provider]["effective"]
