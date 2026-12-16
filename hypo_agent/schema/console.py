from pydantic import Field
from .base import Model, Time, Confidence
from .events import Event
from .journal import Batch, JournalEntry
from .delivery import Delivery
from .sending import SendRequest
from .work import Ask, Task
from .capabilities import CapCall
from .archive import DigestItem
from .trace_results import TraceResult, TRACE_RESULT_NAMES


class TraceStep(Model):
    module: str
    module_name: str
    action: str
    summary: str
    outcome: str
    confidence: Confidence | None = None
    at: Time


class TraceSummary(Model):
    batch: Batch
    summary: str
    last_at: Time
    outcomes: list[str]
    node_ids: list[str]
    person_ids: list[str]
    person_names: list[str] = Field(default_factory=list)
    place_name: str = ""
    category_name: str = ""
    node_names: list[str] = Field(default_factory=list)
    steps: list[TraceStep] = Field(default_factory=list)
    has_blocked_sends: bool = False
    has_unsent_sends: bool = False
    has_open_asks: bool = False
    first_text: str = ""
    channel_name: str = ""
    result: TraceResult | None = None


class TracesResponse(Model):
    items: list[TraceSummary]
    next_before: str | None = None


class TraceResponse(Model):
    batch: Batch
    events: list[Event]
    journal: list[JournalEntry]
    deliveries: list[Delivery]
    sends: list[SendRequest]
    asks: list[Ask]
    cap_calls: list[CapCall]
    tasks: list[Task] = Field(default_factory=list)


class ModuleHealth(Model):
    id: str
    name: str
    processed: int
    failures: int
    ok: bool
    detail: str = ""
    skipped: int = Field(default=0, ge=0)


class ComponentHealth(Model):
    id: str
    name: str
    ok: bool
    detail: str


class OverviewResponse(Model):
    modules: list[ModuleHealth]
    adapters: list[ComponentHealth]
    runtime: ComponentHealth
    config_version: int
    system_journal: list[JournalEntry]
    judge: ComponentHealth | None = None


class Facet(Model):
    id: str
    name: str


class FacetsResponse(Model):
    categories: list[Facet]
    nodes: list[Facet]
    persons: list[Facet]
    outcomes: list[Facet]
    info_classes: list[Facet] = Field(default_factory=list)
    capabilities: list[Facet] = Field(default_factory=list)
    places: list[Facet] = Field(default_factory=list)
    channels: list[Facet] = Field(default_factory=list)
    results: list[Facet] = Field(default_factory=list)
    modules: list[Facet] = Field(default_factory=list)
