"""
@fileoverview Modell-Zuordnung - Auswaehlen, Pruefen und Zuordnen in einem Schritt

@description
Reine Logik hinter der Maske "Use-Case-Konfiguration":

- Katalog-Abgleich: Welche zugeordneten OpenRouter-Modelle stehen noch im Katalog?
- Katalog-Suche: Treffer mit Preis und Kontextfenster fuer das Suchfeld.
- Zuordnen: erst Probe, dann Modell anlegen (falls es fehlt), dann speichern.

Alles, was nach aussen geht (Datenbank, Anbieter-Aufruf), wird hereingereicht.
So laesst sich die Logik ohne MongoDB und ohne Netz testen.

Nicht Teil dieses Moduls: die Laufzeit-Auswahl (LLMConfigManager). Sie bleibt, wie sie ist.

@module core.llm.model_assignment
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol

from ..models.llm_models import LLMModel
from .model_names import normalize_model_name
from .use_cases import UseCase

# Anbieter, deren Modellkatalog wir abfragen koennen.
CATALOG_PROVIDERS = frozenset({"openrouter"})

# Der OpenRouter-Katalog hat mehrere hundert Eintraege. Kommt deutlich weniger an,
# ist die Antwort verdaechtig (Teilantwort, Stoerung) und taugt nicht als Beleg
# dafuer, dass ein Modell verschwunden ist.
MIN_CATALOG_SIZE = 50

# Der Katalog-Endpunkt /models listet keine Embedding-Modelle. Ein Abgleich wuerde
# dort jedes Modell faelschlich als "fehlt" melden.
USE_CASES_WITHOUT_CATALOG = frozenset({UseCase.EMBEDDING.value})

# Use-Cases, die ein Bild als Eingabe bzw. als Ausgabe brauchen (Filter der Suche).
_NEEDS_IMAGE_INPUT = frozenset({
    UseCase.IMAGE2TEXT.value, UseCase.IMAGE_ANALYSIS.value, UseCase.OCR_PDF.value,
})
_NEEDS_IMAGE_OUTPUT = frozenset({UseCase.TEXT2IMAGE.value})

# Zustand des Katalogs
CATALOG_OK = "ok"
CATALOG_UNREACHABLE = "unreachable"
CATALOG_TOO_SMALL = "too_small"

# Ergebnis des Abgleichs je Use-Case
STATUS_LISTED = "listed"            # steht im Katalog
STATUS_MISSING = "missing"          # nicht mehr bei OpenRouter
STATUS_UNCHECKED = "unchecked"      # Katalog nicht brauchbar, keine Aussage
STATUS_NO_CATALOG = "no_catalog"    # Anbieter/Use-Case ohne Katalog, nur Probe moeglich
STATUS_UNASSIGNED = "unassigned"    # nichts zugeordnet

# Ergebnis einer Zuordnung
RESULT_SAVED = "saved"
RESULT_PROBE_FAILED = "probe_failed"
RESULT_NO_PROBE = "no_probe"
RESULT_INVALID = "invalid"
RESULT_SAVE_FAILED = "save_failed"


class ModelRepo(Protocol):
    """Was die Zuordnung vom Modell-Speicher braucht."""

    def get_model(self, model_id: str) -> Optional[LLMModel]: ...
    def create_model(self, model: LLMModel) -> str: ...
    def update_model(self, model_id: str, updates: Dict[str, Any]) -> bool: ...


class UseCaseRepo(Protocol):
    """Was die Zuordnung vom Speicher der Use-Case-Zuordnungen braucht."""

    def set_current_model(self, use_case: str, model_id: str, updated_by: Optional[str] = None) -> bool: ...


@dataclass(frozen=True)
class ProbeResult:
    """Ergebnis einer Probe: hat das Modell fuer diesen Use-Case geantwortet?"""
    ok: bool
    duration_ms: int
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"ok": self.ok, "duration_ms": self.duration_ms, "message": self.message}


@dataclass(frozen=True)
class AssignmentResult:
    """Was beim Zuordnen passiert ist. `saved` ist die einzige Quelle der Wahrheit."""
    result: str
    saved: bool
    message: str
    model_id: Optional[str] = None
    probe: Optional[ProbeResult] = None
    actions: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "result": self.result,
            "saved": self.saved,
            "message": self.message,
            "model_id": self.model_id,
            "probe": self.probe.to_dict() if self.probe else None,
            "actions": list(self.actions),
        }


def split_model_id(model_id: str) -> tuple[str, str]:
    """"openrouter/google/gemini" -> ("openrouter", "google/gemini")."""
    if "/" not in model_id:
        raise ValueError(f"Modell-ID '{model_id}' hat nicht die Form anbieter/modell")
    provider, model_name = model_id.split("/", 1)
    return provider, model_name


def catalog_state(catalog: Optional[List[Dict[str, Any]]]) -> str:
    """Ist der Katalog brauchbar? None = nicht erreichbar."""
    if catalog is None:
        return CATALOG_UNREACHABLE
    if len(catalog) < MIN_CATALOG_SIZE:
        return CATALOG_TOO_SMALL
    return CATALOG_OK


def _catalog_ids(catalog: List[Dict[str, Any]]) -> set[str]:
    """Alle Namen, unter denen der Katalog ein Modell fuehrt (id und canonical_slug)."""
    ids: set[str] = set()
    for entry in catalog:
        for key in ("id", "canonical_slug"):
            value = entry.get(key)
            if isinstance(value, str) and value:
                ids.add(value)
    return ids


def compare_with_catalog(
    assignments: Dict[str, str],
    catalog: Optional[List[Dict[str, Any]]],
) -> Dict[str, str]:
    """
    Gleicht die Zuordnungen (use_case -> model_id) mit dem OpenRouter-Katalog ab.

    Markiert wird nur, wenn der Katalog brauchbar ist. Bei einem nicht erreichbaren
    oder auffaellig kleinen Katalog gibt es fuer OpenRouter-Modelle "unchecked" -
    lieber keine Aussage als ein falscher Alarm.
    """
    state = catalog_state(catalog)
    ids = _catalog_ids(catalog) if catalog is not None and state == CATALOG_OK else set()
    result: Dict[str, str] = {}
    for use_case, model_id in assignments.items():
        if not model_id or "/" not in model_id:
            result[use_case] = STATUS_UNASSIGNED
            continue
        provider, model_name = split_model_id(model_id)
        if provider not in CATALOG_PROVIDERS or use_case in USE_CASES_WITHOUT_CATALOG:
            result[use_case] = STATUS_NO_CATALOG
        elif state != CATALOG_OK:
            result[use_case] = STATUS_UNCHECKED
        elif model_name in ids:
            result[use_case] = STATUS_LISTED
        else:
            result[use_case] = STATUS_MISSING
    return result


def _price_per_million(value: Any) -> Optional[float]:
    """OpenRouter nennt Preise je Token als Text. Hier: USD je 1 Mio. Token."""
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    if price < 0:
        # OpenRouter nutzt -1 fuer "Preis variabel" (Router-Modelle).
        return None
    return round(price * 1_000_000, 4)


def _dict_field(entry: Dict[str, Any], key: str) -> Dict[str, Any]:
    """Ein Unterobjekt des Katalog-Eintrags; fehlt es oder ist es kein Objekt: leer."""
    value = entry.get(key)
    return value if isinstance(value, dict) else {}


def catalog_entry_summary(entry: Dict[str, Any]) -> Dict[str, Any]:
    """Die Angaben eines Katalog-Eintrags, die die Maske zeigt und die wir ablegen."""
    pricing = _dict_field(entry, "pricing")
    architecture = _dict_field(entry, "architecture")
    return {
        "id": entry.get("id"),
        "name": entry.get("name") or entry.get("id"),
        "context_length": entry.get("context_length"),
        "price_input_per_million": _price_per_million(pricing.get("prompt")),
        "price_output_per_million": _price_per_million(pricing.get("completion")),
        "input_modalities": architecture.get("input_modalities") or [],
        "output_modalities": architecture.get("output_modalities") or [],
    }


def _fits_use_case(entry: Dict[str, Any], use_case: str) -> bool:
    """Passt das Modell laut Katalog zum Use-Case? Ohne Angabe im Katalog: ja."""
    architecture = entry.get("architecture")
    if not isinstance(architecture, dict):
        return True
    if use_case in _NEEDS_IMAGE_INPUT:
        modalities = architecture.get("input_modalities")
        return not modalities or "image" in modalities
    if use_case in _NEEDS_IMAGE_OUTPUT:
        modalities = architecture.get("output_modalities")
        return not modalities or "image" in modalities
    return True


def search_catalog(
    catalog: List[Dict[str, Any]],
    query: str,
    use_case: str,
    limit: int = 25,
) -> List[Dict[str, Any]]:
    """
    Sucht im Katalog nach allen Woertern der Anfrage (in id oder Name).
    Treffer, deren id mit der Anfrage beginnt, stehen vorn.
    """
    words = [w for w in query.lower().split() if w]
    hits: List[Dict[str, Any]] = []
    for entry in catalog:
        model_id = entry.get("id")
        if not isinstance(model_id, str) or not _fits_use_case(entry, use_case):
            continue
        haystack = f"{model_id} {entry.get('name') or ''}".lower()
        if all(word in haystack for word in words):
            hits.append(entry)
    needle = query.strip().lower()
    hits.sort(key=lambda e: (not str(e["id"]).lower().startswith(needle) if needle else False, str(e["id"])))
    return [catalog_entry_summary(entry) for entry in hits[:limit]]


def find_catalog_entry(catalog: Optional[List[Dict[str, Any]]], model_name: str) -> Optional[Dict[str, Any]]:
    """Der Katalog-Eintrag zu einem Modellnamen, falls vorhanden."""
    for entry in catalog or []:
        if entry.get("id") == model_name or entry.get("canonical_slug") == model_name:
            return entry
    return None


def ensure_model(
    repo: ModelRepo,
    provider: str,
    model_name: str,
    use_case: str,
    catalog_entry: Optional[Dict[str, Any]] = None,
) -> tuple[str, List[str]]:
    """
    Sorgt dafuer, dass das Modell unter "Available LLMs" steht und den Use-Case traegt.

    Returns:
        (model_id, was getan wurde): "created", "use_case_added", "enabled" - oder leer.
    """
    model_id = f"{provider}/{model_name}"
    actions: List[str] = []
    existing = repo.get_model(model_id)

    if existing is None:
        metadata: Dict[str, Any] = {}
        description: Optional[str] = None
        if catalog_entry:
            summary = catalog_entry_summary(catalog_entry)
            description = str(summary["name"]) if summary.get("name") else None
            metadata = {k: v for k, v in summary.items() if k not in ("id", "name") and v not in (None, [])}
            metadata["source"] = "openrouter-katalog"
        repo.create_model(LLMModel(
            model_id=model_id,
            provider=provider,
            model_name=model_name,
            use_cases=[use_case],
            enabled=True,
            description=description,
            metadata=metadata,
        ))
        return model_id, ["created"]

    updates: Dict[str, Any] = {}
    if use_case not in existing.use_cases:
        updates["use_cases"] = [*existing.use_cases, use_case]
        actions.append("use_case_added")
    if not existing.enabled:
        updates["enabled"] = True
        actions.append("enabled")
    if updates and not repo.update_model(model_id, updates):
        raise RuntimeError(f"Modell {model_id} konnte nicht aktualisiert werden")
    return model_id, actions


def assign_model(
    *,
    use_case: str,
    provider: str,
    model_name: str,
    model_repo: ModelRepo,
    use_case_repo: UseCaseRepo,
    probe: Optional[Callable[[], ProbeResult]],
    force_without_probe: bool = False,
    catalog_entry: Optional[Dict[str, Any]] = None,
    after_save: Optional[Callable[[], None]] = None,
) -> AssignmentResult:
    """
    Pruefen und zuordnen in einem Schritt.

    Reihenfolge: Probe -> Modell anlegen (falls es fehlt) -> Zuordnung speichern.
    Scheitert die Probe, wird nichts angelegt und nichts gespeichert; die alte
    Zuordnung bleibt stehen. `force_without_probe` gilt nur, wenn es fuer den
    Use-Case gar keine Probe gibt (probe=None) - eine gescheiterte Probe laesst
    sich damit nicht uebergehen.
    """
    known = {uc.value for uc in UseCase}
    if use_case not in known:
        return AssignmentResult(RESULT_INVALID, False, f"Unbekannter Use-Case: '{use_case}'")
    provider = (provider or "").strip().lower()
    model_name = normalize_model_name(provider, model_name)
    if not provider or not model_name:
        return AssignmentResult(RESULT_INVALID, False, "Anbieter und Modell sind erforderlich")
    model_id = f"{provider}/{model_name}"

    probe_result: Optional[ProbeResult] = None
    if probe is None:
        if not force_without_probe:
            return AssignmentResult(
                RESULT_NO_PROBE, False,
                "Fuer diesen Use-Case gibt es keine Probe. Nichts gespeichert.",
                model_id=model_id,
            )
    else:
        probe_result = probe()
        if not probe_result.ok:
            return AssignmentResult(
                RESULT_PROBE_FAILED, False,
                f"Probe gescheitert: {probe_result.message}. Die bisherige Zuordnung bleibt.",
                model_id=model_id, probe=probe_result,
            )

    _, actions = ensure_model(model_repo, provider, model_name, use_case, catalog_entry)
    if not use_case_repo.set_current_model(use_case, model_id):
        return AssignmentResult(
            RESULT_SAVE_FAILED, False,
            "Die Zuordnung konnte nicht gespeichert werden.",
            model_id=model_id, probe=probe_result, actions=actions,
        )
    if after_save:
        after_save()
    message = "Zugeordnet." if probe_result else "Ohne Probe zugeordnet."
    return AssignmentResult(RESULT_SAVED, True, message, model_id=model_id, probe=probe_result, actions=actions)
