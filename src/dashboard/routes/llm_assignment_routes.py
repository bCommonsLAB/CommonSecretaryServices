"""
@fileoverview LLM-Zuordnung - Endpunkte fuer "auswaehlen, pruefen, zuordnen" in einem Schritt

@description
Haengt drei Endpunkte an das bestehende Blueprint der LLM-Konfiguration:

- GET  /llm-config/api/assignment/overview  Zuordnungen mit Katalog-Abgleich
- GET  /llm-config/api/assignment/search    Suche nach Modellen fuer einen Use-Case
- POST /llm-config/api/assignment/assign    Probe, Modell anlegen (falls es fehlt), speichern

Die Logik liegt in core/llm/model_assignment.py und core/llm/model_probe.py; hier
steht nur die Verdrahtung mit Datenbank, Anbietern und Katalog.

@module dashboard.routes.llm_assignment_routes
"""
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false

import threading
import time
from typing import Any, Callable, Dict, List, Optional

from flask import jsonify, request

from src.core.llm import LLMConfigManager, ProviderManager, UseCase
from src.core.llm import model_assignment as ma
from src.core.llm.model_names import normalize_model_name
from src.core.llm.model_probe import NO_PROBE_REASONS, PROBE_LABELS, probe_kind, run_probe
from src.core.mongodb.llm_model_repository import LLMModelRepository, LLMUseCaseConfigRepository
from src.utils.logger import get_logger

from .llm_config_routes import USE_CASE_LABELS, llm_config

logger = get_logger(process_id="llm-assignment")

# Der Katalog wird kurz zwischengespeichert, damit nicht jeder Tastendruck im
# Suchfeld eine Anfrage an OpenRouter ausloest.
_CATALOG_TTL_SECONDS = 300
_catalog_lock = threading.Lock()
_catalog_cache: Dict[str, Any] = {"at": 0.0, "data": None}


def _build_provider(provider_name: str) -> Any:
    """Anbieter-Instanz aus der Konfiguration; Fehler mit klarem Text."""
    config = LLMConfigManager().get_provider_config(provider_name)
    if not config:
        raise RuntimeError(f"Anbieter '{provider_name}' ist nicht konfiguriert")
    if not config.enabled:
        raise RuntimeError(f"Anbieter '{provider_name}' ist abgeschaltet")
    if not config.api_key or config.api_key == "not-configured":
        raise RuntimeError(f"Für Anbieter '{provider_name}' ist kein API-Schlüssel hinterlegt")
    kwargs = config.additional_config.copy()
    if config.available_models:
        kwargs["available_models"] = config.available_models
    return ProviderManager().get_provider(
        provider_name=config.name, api_key=config.api_key, base_url=config.base_url, **kwargs
    )


def get_openrouter_catalog(refresh: bool = False) -> Optional[List[Dict[str, Any]]]:
    """
    Der OpenRouter-Katalog oder None, wenn er nicht erreichbar ist.

    Nur eine brauchbare Antwort wird zwischengespeichert; ein Fehlschlag wird beim
    naechsten Aufruf neu versucht.
    """
    with _catalog_lock:
        fresh = time.time() - float(_catalog_cache["at"]) < _CATALOG_TTL_SECONDS
        if not refresh and fresh and _catalog_cache["data"] is not None:
            return _catalog_cache["data"]
    try:
        fetched = _build_provider("openrouter").fetch_models_from_api()
    except Exception as exc:
        logger.warning(f"OpenRouter-Katalog nicht abrufbar: {exc}")
        return None
    if not isinstance(fetched, list):
        logger.warning("OpenRouter-Katalog nicht abrufbar: keine Liste erhalten")
        return None
    catalog = [entry for entry in fetched if isinstance(entry, dict)]
    if ma.catalog_state(catalog) == ma.CATALOG_OK:
        with _catalog_lock:
            _catalog_cache["at"] = time.time()
            _catalog_cache["data"] = catalog
    return catalog


def _catalog_message(state: str, size: int) -> str:
    if state == ma.CATALOG_OK:
        return f"OpenRouter-Katalog abgeglichen ({size} Modelle)."
    if state == ma.CATALOG_TOO_SMALL:
        return (
            f"Der OpenRouter-Katalog kam auffällig klein zurück ({size} Modelle). "
            "Es wird nichts als fehlend markiert."
        )
    return "Der OpenRouter-Katalog ist gerade nicht erreichbar. Es wird nichts als fehlend markiert."


@llm_config.route('/llm-config/api/assignment/overview', methods=['GET'])
def assignment_overview_api() -> Any:
    """Zuordnungen aller Use-Cases mit Katalog-Abgleich. Aendert nichts."""
    try:
        assignments = LLMUseCaseConfigRepository().get_all_use_case_configs()
        catalog = get_openrouter_catalog(refresh=request.args.get('refresh') == '1')
        state = ma.catalog_state(catalog)
        statuses = ma.compare_with_catalog(assignments, catalog)

        rows: List[Dict[str, Any]] = []
        for use_case in (uc.value for uc in UseCase):
            model_id = assignments.get(use_case)
            kind = probe_kind(use_case)
            rows.append({
                "use_case": use_case,
                "label": USE_CASE_LABELS.get(use_case, use_case),
                "model_id": model_id,
                "catalog_status": statuses.get(use_case, ma.STATUS_UNASSIGNED),
                "has_probe": kind is not None,
                "probe_label": PROBE_LABELS[kind] if kind else None,
                "no_probe_reason": None if kind else NO_PROBE_REASONS[use_case],
            })
        return jsonify({
            "status": "success",
            "data": {
                "use_cases": rows,
                "catalog": {
                    "state": state,
                    "size": len(catalog) if catalog is not None else 0,
                    "message": _catalog_message(state, len(catalog) if catalog is not None else 0),
                },
                "catalog_providers": sorted(ma.CATALOG_PROVIDERS),
                "use_cases_without_catalog": sorted(ma.USE_CASES_WITHOUT_CATALOG),
            },
        })
    except Exception as exc:
        logger.error(f"Fehler bei der Zuordnungs-Übersicht: {exc}")
        return jsonify({"status": "error", "message": str(exc)}), 500


@llm_config.route('/llm-config/api/assignment/search', methods=['GET'])
def assignment_search_api() -> Any:
    """
    Modelle fuer einen Use-Case suchen.

    OpenRouter: Treffer aus dem Katalog (mit Preis und Kontextfenster).
    Andere Anbieter: kein Katalog - Treffer aus "Available LLMs"; ein neuer Name
    laesst sich frei eingeben und wird durch die Probe geprueft.
    """
    try:
        use_case = request.args.get('use_case', '')
        provider = request.args.get('provider', '').strip().lower()
        query = request.args.get('q', '').strip()
        if use_case not in {uc.value for uc in UseCase}:
            return jsonify({"status": "error", "message": f"Unbekannter Use-Case: '{use_case}'"}), 400
        if not provider:
            return jsonify({"status": "error", "message": "provider fehlt"}), 400

        known_models = [m for m in LLMModelRepository().get_all_models() if m.provider == provider]
        known_names = {m.model_name for m in known_models}
        uses_catalog = provider in ma.CATALOG_PROVIDERS and use_case not in ma.USE_CASES_WITHOUT_CATALOG

        if uses_catalog:
            catalog = get_openrouter_catalog()
            state = ma.catalog_state(catalog)
            if catalog is None or state != ma.CATALOG_OK:
                return jsonify({"status": "success", "data": {
                    "source": "catalog", "catalog_state": state, "hits": [],
                    "message": _catalog_message(state, len(catalog) if catalog is not None else 0),
                }})
            hits = ma.search_catalog(catalog, query, use_case)
            for hit in hits:
                hit["model_name"] = hit["id"]
                hit["known"] = hit["id"] in known_names
            return jsonify({"status": "success", "data": {
                "source": "catalog", "catalog_state": state, "hits": hits,
            }})

        words = query.lower().split()
        matching = [m for m in known_models if all(w in m.model_name.lower() for w in words)]
        # Modelle, die den Use-Case schon tragen, zuerst.
        matching.sort(key=lambda m: (use_case not in m.use_cases, m.model_name))
        hits = [{
            "model_name": m.model_name, "name": m.description or m.model_name,
            "known": True, "enabled": m.enabled, "carries_use_case": use_case in m.use_cases,
        } for m in matching[:25]]
        typed = normalize_model_name(provider, query)
        if typed and typed not in known_names:
            hits.append({"model_name": typed, "name": typed, "known": False, "free_entry": True})
        return jsonify({"status": "success", "data": {"source": "known_models", "hits": hits}})
    except Exception as exc:
        logger.error(f"Fehler bei der Modellsuche: {exc}")
        return jsonify({"status": "error", "message": str(exc)}), 500


@llm_config.route('/llm-config/api/assignment/assign', methods=['POST'])
def assignment_assign_api() -> Any:
    """
    Pruefen und zuordnen.

    Request Body:
        use_case, provider, model_name
        force_without_probe: nur wirksam, wenn es fuer den Use-Case keine Probe gibt

    Die Antwort ist auch bei gescheiterter Probe HTTP 200 mit saved=false: Die
    Maske zeigt den Fehlertext, gespeichert wurde nichts.
    """
    try:
        data = request.get_json(silent=True) or {}
        use_case = str(data.get('use_case') or '')
        provider = str(data.get('provider') or '').strip().lower()
        model_name = normalize_model_name(provider, str(data.get('model_name') or ''))
        if use_case not in {uc.value for uc in UseCase}:
            return jsonify({"status": "error", "message": f"Unbekannter Use-Case: '{use_case}'"}), 400

        kind = probe_kind(use_case)
        probe: Optional[Callable[[], ma.ProbeResult]] = None
        if kind is not None:
            probe = lambda: run_probe(use_case, model_name, lambda: _build_provider(provider))  # noqa: E731

        catalog_entry = None
        if provider in ma.CATALOG_PROVIDERS:
            catalog_entry = ma.find_catalog_entry(get_openrouter_catalog(), model_name)

        result = ma.assign_model(
            use_case=use_case,
            provider=provider,
            model_name=model_name,
            model_repo=LLMModelRepository(),
            use_case_repo=LLMUseCaseConfigRepository(),
            probe=probe,
            force_without_probe=bool(data.get('force_without_probe')),
            catalog_entry=catalog_entry,
            after_save=lambda: LLMConfigManager().reload_config(),
        )
        logger.info(
            f"Zuordnung {use_case} -> {result.model_id}: {result.result} "
            f"(gespeichert: {result.saved}, Aktionen: {result.actions})"
        )
        payload = result.to_dict()
        payload["no_probe_reason"] = None if kind else NO_PROBE_REASONS[use_case]
        status_code = 400 if result.result == ma.RESULT_INVALID else 200
        return jsonify({"status": "success" if status_code == 200 else "error", "data": payload,
                        "message": result.message}), status_code
    except Exception as exc:
        logger.error(f"Fehler beim Zuordnen: {exc}")
        return jsonify({"status": "error", "message": str(exc)}), 500
