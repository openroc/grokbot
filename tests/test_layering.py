"""Machine-checked layering rules for the ``grokbot`` package.

The package is split into layers.  A module may import a module of the same
layer or of a **lower** layer; it may never import a module of a *higher*
layer (an "upward" import).  The contract layer (L1) sits below every runtime
layer, so anybody may depend on it - it only depends on the kernel.

Layer numbers (higher number = higher layer):

===== ==========================================================
Layer  Modules
===== ==========================================================
L0     ``errors``, ``logging_setup``, ``models``, ``config``
L1     ``llm.schema``, ``screening``, ``strategy.base``,
       ``strategy.provider``
L2     ``http``, ``clients.binance``, ``marketdata.*``,
       ``features.indicators``, ``intel.*``, ``triggers``
L3     ``strategy.grok_strategy``, ``strategy.strategies``,
       ``risk.*``
L4     ``llm.grok``, ``llm.prompts``, ``llm.tools``, ``decision``
L5     ``execution.*``, ``audit``, ``monitoring``, ``alerts``,
       ``killswitch``, ``archive``
L6     ``app``, ``web.*``
L7     ``cli``, ``simulation.*``
===== ==========================================================

The strategy layer (L3) deliberately sits *below* the model runtime (L4): a
strategy expresses intent and applies the deterministic contracts, the model
runtime is an implementation detail that is plugged in from above by the
composition root.  A strategy that imported the decision runtime would
therefore be an upward import - and is refused by the rules below.

Package ``__init__`` modules are *aggregation points*, not layered modules:
``grokbot.llm`` re-exports its members, which are layered individually.
Their edges are still resolved (and reported in the graph), but they never
count as a violation.

The rules are checked here, so a future change that reintroduces an upward
dependency fails the test suite instead of silently re-coupling the layers.
See ``docs/ARCHITECTURE.md`` for the full dependency map.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = REPO_ROOT / "src" / "grokbot"
PACKAGE_NAME = "grokbot"
ARCHITECTURE_DOC = REPO_ROOT / "docs" / "ARCHITECTURE.md"

#: Layer number of every module of the package (package-relative, dotted).
LAYERS: dict[str, int] = {
    # L0 - kernel
    "errors": 0,
    "logging_setup": 0,
    "models": 0,
    "config": 0,
    # L1 - contracts (may be imported by every layer)
    "llm.schema": 1,
    "screening": 1,
    "strategy.base": 1,
    "strategy.provider": 1,
    # L2 - infrastructure
    "http": 2,
    "clients.binance": 2,
    "marketdata.collector": 2,
    "marketdata.recorder": 2,
    "marketdata.snapshot": 2,
    "features.indicators": 2,
    "intel.news": 2,
    "intel.sentiment": 2,
    "triggers": 2,
    # L3 - strategies and risk
    "strategy.grok_strategy": 3,
    "strategy.strategies": 3,
    "risk.guards": 3,
    "risk.manager": 3,
    # L4 - cognition (the model and the decision runtime)
    "llm.grok": 4,
    "llm.prompts": 4,
    "llm.tools": 4,
    "decision": 4,
    # L5 - execution and side effects
    "execution.broker": 5,
    "execution.engine": 5,
    "execution.live": 5,
    "execution.paper": 5,
    "audit": 5,
    "monitoring": 5,
    "alerts": 5,
    "killswitch": 5,
    "archive": 5,
    # L6 - application and presentation
    "app": 6,
    "web.server": 6,
    "web.state": 6,
    # L7 - entry points and simulation
    "cli": 7,
    "simulation.backtest": 7,
    "simulation.replay": 7,
    "simulation.synthetic": 7,
    "simulation.metrics": 7,
}

#: Human readable layer names (used in the documentation).
LAYER_NAMES: dict[int, str] = {
    0: "内核 kernel",
    1: "契约 contracts",
    2: "基础设施 infrastructure",
    3: "策略与风控 strategy",
    4: "认知 cognition",
    5: "执行与副作用 execution",
    6: "应用与展示 application",
    7: "入口与仿真 entry",
}

#: Modules that must never be imported from the strategy layer.
DECISION_RUNTIME = ("decision", "llm.grok")


# -- package introspection ---------------------------------------------------


@dataclass(frozen=True)
class Module:
    """One python file of the package."""

    name: str
    path: Path
    is_package: bool

    @property
    def base_parts(self) -> list[str]:
        """The package the module lives in (its own name for packages)."""
        parts = self.name.split(".") if self.name else []
        return parts if self.is_package else parts[:-1]


def discover_modules(root: Path = PACKAGE_ROOT) -> list[Module]:
    """Return every python module of the package."""
    modules: list[Module] = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        parts = list(relative.parts)
        if parts[-1] == "__init__.py":
            parts = parts[:-1]
            is_package = True
        else:
            parts[-1] = parts[-1][:-3]
            is_package = False
        modules.append(Module(".".join(parts), path, is_package))
    return modules


def known_file_modules(modules: list[Module]) -> set[str]:
    """The names of the modules that carry a layer (packages excluded)."""
    return {m.name for m in modules if not m.is_package}


# -- import resolution -------------------------------------------------------


def strip_package(name: str) -> str:
    """Return the package-relative dotted name of an absolute import."""
    if not name:
        return ""
    if name == PACKAGE_NAME:
        return ""
    if name.startswith(PACKAGE_NAME + "."):
        return name[len(PACKAGE_NAME) + 1 :]
    return ""


def relative_target(base: list[str], level: int, module: str | None) -> str:
    """Resolve a relative import against the package of the importing file."""
    if level - 1 > len(base):
        raise ValueError(f"relative import beyond the top-level package: level={level}")
    parts = list(base[: len(base) - (level - 1)])
    if module:
        parts.extend(module.split("."))
    return ".".join(parts)


def import_candidates(source: str, module: Module) -> list[str]:
    """Return the package-relative targets imported by ``source``.

    Both the imported module and the imported names are candidates, because
    ``from . import schema`` imports the *submodule* ``schema`` while
    ``from .schema import TradingDecision`` imports the *module* ``.schema``.
    """
    tree = ast.parse(source)
    candidates: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                relative = strip_package(alias.name)
                if relative:
                    candidates.append(relative)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                target = relative_target(module.base_parts, node.level, node.module)
            else:
                target = strip_package(node.module or "")
            if target:
                candidates.append(target)
            for alias in node.names:
                if target:
                    candidates.append(f"{target}.{alias.name}")
    return candidates


def resolve(target: str, known: set[str]) -> str | None:
    """Return the known module a dotted target belongs to (longest prefix)."""
    if not target:
        return None
    parts = target.split(".")
    for cut in range(len(parts), 0, -1):
        candidate = ".".join(parts[:cut])
        if candidate in known:
            return candidate
    return None


def edges_of(source: str, module: Module, known: set[str]) -> set[str]:
    """Return the layered modules imported by ``source``."""
    found: set[str] = set()
    for candidate in import_candidates(source, module):
        target = resolve(candidate, known)
        if target and target != module.name:
            found.add(target)
    return found


def upward_imports(source: str, module: Module, known: set[str]) -> list[tuple[str, str]]:
    """Return the (target, reason) pairs of imports that point upwards."""
    violations: list[tuple[str, str]] = []
    source_layer = LAYERS.get(module.name)
    if source_layer is None:
        return violations
    for target in sorted(edges_of(source, module, known)):
        target_layer = LAYERS.get(target)
        if target_layer is None:
            violations.append((target, f"{target} has no layer"))
        elif target_layer > source_layer:
            violations.append(
                (
                    target,
                    f"{module.name} (L{source_layer}) imports {target} (L{target_layer})",
                )
            )
    return violations


# -- the graph of the real package ------------------------------------------


@pytest.fixture(scope="module")
def modules() -> list[Module]:
    return discover_modules()


@pytest.fixture(scope="module")
def known(modules: list[Module]) -> set[str]:
    return known_file_modules(modules)


def test_every_module_has_a_layer(modules: list[Module]) -> None:
    """A new module must be placed in a layer, otherwise it is unchecked."""
    unclassified = sorted(
        m.name for m in modules if not m.is_package and m.name not in LAYERS
    )
    assert not unclassified, f"modules without a layer: {unclassified}"


def test_layer_table_matches_the_package(modules: list[Module]) -> None:
    """The layer table must not mention modules that do not exist."""
    existing = {m.name for m in modules if not m.is_package}
    stale = sorted(set(LAYERS) - existing)
    assert not stale, f"layer table mentions unknown modules: {stale}"


def test_no_upward_imports(modules: list[Module], known: set[str]) -> None:
    """No module may import a module of a higher layer."""
    violations: list[str] = []
    for module in modules:
        if module.is_package or module.name not in LAYERS:
            continue  # packages are aggregation points, not layered modules
        source = module.path.read_text(encoding="utf-8")
        for target, reason in upward_imports(source, module, known):
            violations.append(reason)
    assert not violations, "upward imports found:\n" + "\n".join(violations)


def test_contract_layer_may_be_imported_by_every_layer(modules: list[Module]) -> None:
    """The contract layer is the only layer that everybody may depend on."""
    contracts = {name for name, layer in LAYERS.items() if layer == 1}
    assert contracts == {"llm.schema", "screening", "strategy.base", "strategy.provider"}
    for module in modules:
        if module.is_package or module.name not in LAYERS:
            continue
        source = module.path.read_text(encoding="utf-8")
        for target in edges_of(source, module, known_file_modules(modules)):
            if target in contracts:
                assert LAYERS[module.name] >= 1


def test_strategy_layer_does_not_import_the_decision_runtime(
    modules: list[Module], known: set[str]
) -> None:
    """The strategy layer must not depend on the decision runtime."""
    offenders: list[str] = []
    for module in modules:
        if not module.name.startswith("strategy."):
            continue
        if module.name in ("strategy.base", "strategy.provider"):
            continue  # the contracts themselves
        source = module.path.read_text(encoding="utf-8")
        for target in edges_of(source, module, known):
            if target in DECISION_RUNTIME:
                offenders.append(f"{module.name} imports {target}")
    assert not offenders, "strategy layer depends on the runtime:\n" + "\n".join(offenders)


# -- the checker itself ------------------------------------------------------


def test_checker_flags_a_synthetic_upward_import(modules: list[Module]) -> None:
    """A deliberately illegal import must be detected."""
    module = Module("strategy.grok_strategy", Path("."), False)
    known = known_file_modules(modules)
    source = "from ..llm.grok import GrokClient\n"
    violations = upward_imports(source, module, known)
    assert violations, "the checker did not flag an upward import"
    assert "llm.grok" in violations[0][0]

    legal = "from ..screening import screen_decision\nfrom ..models import MarketSnapshot\n"
    assert not upward_imports(legal, module, known)


def test_checker_resolves_relative_imports(modules: list[Module]) -> None:
    """Relative imports are resolved against the package of the file."""
    known = known_file_modules(modules)

    # "from . import schema" inside grokbot/llm/grok.py -> grokbot.llm.schema
    inside_llm = Module("llm.grok", Path("."), False)
    assert "llm.schema" in edges_of("from . import schema\n", inside_llm, known)

    # "from ..models import ..." inside grokbot/llm/grok.py -> grokbot.models
    assert "models" in edges_of("from ..models import OrderBook\n", inside_llm, known)

    # "from ..decision import ..." inside grokbot/strategy/grok_strategy.py
    inside_strategy = Module("strategy.grok_strategy", Path("."), False)
    assert "decision" in edges_of("from ..decision import DecisionEngine\n", inside_strategy, known)

    # "from .base import Signal" inside grokbot/strategy/grok_strategy.py
    assert "strategy.base" in edges_of("from .base import Signal\n", inside_strategy, known)


def test_package_init_aggregation_edges_are_not_violations(
    modules: list[Module], known: set[str]
) -> None:
    """A package ``__init__`` re-exporting its members is not a violation."""
    package = Module("llm", Path("."), True)
    source = (
        "from .grok import GrokClient\n"
        "from .prompts import build_messages\n"
        "from .schema import TradingDecision\n"
    )
    edges = edges_of(source, package, known)
    assert edges == {"llm.grok", "llm.prompts", "llm.schema"}
    # A package has no layer of its own, so it can never be a violation.
    assert not upward_imports(source, package, known)

    # The real package files must behave the same way.
    for module in modules:
        if not module.is_package:
            continue
        text = module.path.read_text(encoding="utf-8")
        assert not upward_imports(text, module, known), f"{module.name}"


def test_package_imports_resolve_to_modules_not_to_the_package(
    modules: list[Module], known: set[str]
) -> None:
    """``from . import x`` must not be attributed to the package itself."""
    inside_llm = Module("llm.grok", Path("."), False)
    edges = edges_of("from . import schema\n", inside_llm, known)
    assert "llm.schema" in edges
    assert "llm" not in edges  # the package itself carries no layer


# -- public API --------------------------------------------------------------


def test_public_api_of_the_decision_module_is_stable() -> None:
    """``grokbot.decision`` keeps its historical public surface."""
    from grokbot import decision

    for name in (
        "DecisionEngine",
        "DecisionOutcome",
        "SnapshotBuilder",
        "build_grok_client",
        "hold_signal",
        "map_action",
        "reference_price",
        "screen_adjustment",
        "screen_decision",
        "size_weight",
        "stop_on_correct_side",
        "take_profit_on_correct_side",
    ):
        assert hasattr(decision, name), f"grokbot.decision lost {name}"
        assert name in decision.__all__, f"{name} is missing from decision.__all__"


def test_public_api_of_the_strategy_module_is_stable() -> None:
    """``grokbot.strategy.grok_strategy`` keeps its public surface."""
    from grokbot.strategy import grok_strategy

    for name in ("GrokStrategy", "RecordedDecisionStrategy", "snapshot_from_book"):
        assert hasattr(grok_strategy, name), f"grokbot.strategy.grok_strategy lost {name}"


def test_strategy_registry_is_stable() -> None:
    """The registry names are part of the public configuration contract."""
    from grokbot.strategy.strategies import STRATEGY_REGISTRY

    assert STRATEGY_REGISTRY["grok"].__name__ == "GrokStrategy"
    assert STRATEGY_REGISTRY["grok_replay"].__name__ == "RecordedDecisionStrategy"


def test_grok_strategy_works_with_an_injected_provider() -> None:
    """The strategy layer talks to a provider, not to the decision runtime."""
    from decimal import Decimal

    from grokbot.config import RiskConfig
    from grokbot.models import OrderBook, Portfolio
    from grokbot.strategy.base import Action, Signal, StrategyContext
    from grokbot.strategy.grok_strategy import GrokStrategy

    class FakeOutcome:
        def __init__(self, symbol: str) -> None:
            self.signal = Signal(
                action=Action.BUY,
                token_id=symbol,
                price=Decimal("10"),
                strategy="grok",
            )
            self.error = ""

    class FakeProvider:
        def __init__(self) -> None:
            self.risk = RiskConfig()
            self.seen: list[str] = []

        def decide(self, symbol, snapshot, portfolio=None):  # noqa: ANN001, ANN201
            self.seen.append(symbol)
            return FakeOutcome(symbol)

    provider = FakeProvider()
    strategy = GrokStrategy(engine=provider)
    context = StrategyContext(
        book=OrderBook(token_id="BTCUSDT"), portfolio=Portfolio(cash=Decimal("1000"))
    )
    signal = strategy.on_book(context)
    assert signal.action is Action.BUY
    assert provider.seen == ["BTCUSDT"]


def test_grok_strategy_refuses_a_provider_without_risk_configuration() -> None:
    """A provider without a risk configuration must fail loudly."""
    from grokbot.strategy.grok_strategy import GrokStrategy

    class ProviderWithoutRisk:
        def decide(self, symbol, snapshot, portfolio=None):  # noqa: ANN001, ANN201
            raise AssertionError("must not be called")

    with pytest.raises(TypeError):
        GrokStrategy(engine=ProviderWithoutRisk())


# -- documentation -----------------------------------------------------------


def test_architecture_document_lists_every_layer() -> None:
    """The documented layer map must not drift away from the layer table."""
    assert ARCHITECTURE_DOC.exists(), "docs/ARCHITECTURE.md is missing"
    text = ARCHITECTURE_DOC.read_text(encoding="utf-8")
    for layer, name in LAYER_NAMES.items():
        assert f"L{layer}" in text, f"docs/ARCHITECTURE.md does not mention L{layer}"
        assert name.split()[0] in text, f"docs/ARCHITECTURE.md does not mention {name}"
    for module in LAYERS:
        assert module in text, f"docs/ARCHITECTURE.md does not mention {module}"
