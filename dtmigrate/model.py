"""Internal, source-agnostic model. Every extractor normalises into these types."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class MetricRef:
    """One metric referenced by a query, e.g. node_load1{instance="$node"}."""
    name: str
    labels: dict[str, tuple[str, str]] = field(default_factory=dict)  # label -> (op, value)


@dataclass
class Query:
    source: str                 # grafana | appd | opsview
    expr: str                   # original expression / metric path / check args
    ref_id: str = "A"
    metrics: list[MetricRef] = field(default_factory=list)
    aggregation: str | None = None      # avg | sum | max | min | count
    group_by: list[str] = field(default_factory=list)
    functions: list[str] = field(default_factory=list)
    has_arithmetic: bool = False
    legend: str = ""
    ast: object = None          # promql AST (grafana only); None if not parsed
    parse_error: str = ""
    spec: dict | None = None    # appd: series spec (path / relative path + entity criteria / boolean expression)
    resolved: object = None     # appd: pre-resolved Translation (with .dql) from the AppD metric/entity maps


@dataclass
class Threshold:
    level: str                  # warning | critical
    value: float
    condition: str = "ABOVE"    # ABOVE | BELOW
    unit: str = ""


@dataclass
class Panel:
    id: str
    title: str
    kind: str                   # row | timeseries | stat | gauge | text | table | other
    x: int = 0                  # 24-column grid, already flattened (no nesting)
    y: int = 0
    w: int = 12
    h: int = 8
    queries: list[Query] = field(default_factory=list)
    thresholds: list[Threshold] = field(default_factory=list)
    unit: str = ""
    text: str = ""
    source_type: str = ""       # original panel/widget type, for the report


@dataclass
class Variable:
    name: str
    label: str                  # source label the variable selects (e.g. instance)
    title: str = ""


@dataclass
class Dashboard:
    source: str
    uid: str
    title: str
    panels: list[Panel] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    variables: list[Variable] = field(default_factory=list)
    folder: str = ""


@dataclass
class AppdScope:
    """What an AppD health rule affects (docs/appd-workstream.md §1.2). All lists hold AppD names."""
    entity_type: str = ""           # affectedEntityType
    level: str = ""                 # ALL | SPECIFIC | PATTERN | TIERS | TAGS | NODES | ...
    tiers: list[str] = field(default_factory=list)
    nodes: list[str] = field(default_factory=list)
    bts: list[str] = field(default_factory=list)
    pattern: tuple[str, str, bool] | None = None    # (matchTo, matchValue, shouldNot)
    backends: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    node_type: str = ""             # ALL_NODES | JAVA_NODES | DOT_NET_NODES | PHP_NODES
    tier_or_node: str = ""          # TIER_AFFECTED_ENTITIES | NODE_AFFECTED_ENTITIES
    entity_name: str = ""           # CUSTOM affectedEntityName / JMX instance
    metric_root: str = ""           # JMX affects.metricPath
    match_type: str = ""            # evalMatchingCriteria: AVERAGE | ANY_NODE | PERCENTAGE_NODES | NUMBER_OF_NODES
    match_value: float | None = None


@dataclass
class Condition:
    """One AppD health-rule condition (A..H)."""
    short: str
    name: str = ""
    kind: str = "static"            # static | baseline | expression
    path: str = ""
    agg: str = "VALUE"              # metricAggregateFunction
    op: str = ""                    # ABOVE | BELOW (static/expression) ; baseline uses baseline_cond
    value: float | None = None
    baseline_name: str = ""
    baseline_unit: str = ""
    baseline_cond: str = ""
    expression: str = ""            # METRIC_EXPRESSION text, e.g. ({errors} / {calls}) * 100
    vars: list[tuple[str, str, str]] = field(default_factory=list)   # (variableName, metricPath, aggregate)
    no_data: bool = False


@dataclass
class Alert:
    source: str
    uid: str
    name: str
    query: Query
    thresholds: list[Threshold] = field(default_factory=list)
    window_minutes: int = 5
    alert_on_no_data: bool = False
    description: str = ""
    labels: dict[str, str] = field(default_factory=dict)
    folder: str = ""
    notes: list[str] = field(default_factory=list)   # extraction-time caveats
    # AppD only (defaults keep Grafana/Opsview unaffected): one Alert per (rule, severity)
    level: str = ""                 # critical | warning
    scope: AppdScope | None = None
    conditions: list[Condition] = field(default_factory=list)
    aggregation: str = "ANY"        # ALL | ANY | CUSTOM
    expression: str = ""            # CUSTOM conditionExpression, e.g. "A AND (B OR C)"
    schedule: str = ""
    enabled: bool = True
    rule_id: str = ""
    disposition: object = None      # filled by transform/appd_rules.decide
