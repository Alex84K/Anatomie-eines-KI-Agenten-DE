"""Kapitel 3. Ausfallsicherheit: Was tun, wenn Anbieter oder Werkzeug ausfällt.

Ohne externe Abhängigkeiten. Klassische Muster verteilter Systeme, eins zu eins
auf den Agenten übertragen:
  * Wiederholung mit exponentiellem Backoff und Jitter — nur bei vorübergehenden Fehlern;
  * Schutzschalter (Circuit Breaker) pro Anbieter;
  * Anbieterkette und Policy für den Fall, dass alle ausfallen: fail closed / fail open / Degradierung;
  * Idempotenzschlüssel für Werkzeuge mit Seiteneffekten.
Uhr, sleep und random werden als Parameter übergeben — so ist das Verhalten ohne Warten testbar.
"""
from __future__ import annotations

import hashlib
import json
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

# 429 — Rate Limit; 529 — Overloaded bei Anthropic; 500/502/503/504 — Fehler und Nichtverfügbarkeit.
RETRYABLE = frozenset({429, 500, 502, 503, 504, 529})


class ProviderError(Exception):
    def __init__(self, status: int, retry_after: float | None = None):
        super().__init__(f"HTTP {status}")
        self.status, self.retry_after = status, retry_after


def is_transient(exc: Exception) -> bool:
    """Ist der Fehler vorübergehend? 400 / 401 / 404 heilt keine Wiederholung, und sie dürfen
    den Schutzschalter nicht auslösen."""
    if isinstance(exc, ProviderError):
        return exc.status in RETRYABLE
    return isinstance(exc, (TimeoutError, ConnectionError))


# ---------- Wiederholung mit Jitter ----------

def retry(fn: Callable[[], Any], *, attempts: int = 3, base_s: float = 0.5, cap_s: float = 8.0,
          sleep: Callable[[float], None] = time.sleep,
          rand: Callable[[], float] = random.random) -> Any:
    """Full Jitter: Pause = random(0, min(cap, base·2^n)). Jitter verteilt die Wiederholungen der Clients
    zeitlich, sonst schlagen nach einem Ausfall alle gleichzeitig beim Anbieter auf.
    Retry-After des Anbieters wird respektiert: Die Pause ist nicht kürzer als angegeben."""
    for n in range(attempts):
        try:
            return fn()
        except Exception as e:
            if not is_transient(e) or n == attempts - 1:
                raise
            delay = rand() * min(cap_s, base_s * 2 ** n)
            if isinstance(e, ProviderError) and e.retry_after:
                delay = max(delay, e.retry_after)
            sleep(delay)


# ---------- Schutzschalter ----------

class CircuitOpen(Exception):
    """Schutzschalter offen: Der Anbieter wird nicht aufgerufen, der Fehler kommt sofort zurück."""


class CircuitBreaker:
    """closed → (N vorübergehende Fehler in Folge) → open → (Pause) → half_open → (Erfolg) → closed.

    Im Zustand open verschwenden Anfragen keine Zeit auf einen sicher ausgefallenen Anbieter
    und überlasten ihn nicht zusätzlich mit Wiederholungen.
    """

    def __init__(self, name: str, failure_threshold: int = 5, reset_after_s: float = 30.0,
                 clock: Callable[[], float] = time.monotonic):
        self.name, self.failure_threshold, self.reset_after_s, self.clock = (
            name, failure_threshold, reset_after_s, clock)
        self.failures = 0
        self.opened_at: float | None = None

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half_open" if self.clock() - self.opened_at >= self.reset_after_s else "open"

    def call(self, fn: Callable[[], Any]) -> Any:
        if self.state == "open":
            raise CircuitOpen(self.name)
        try:
            result = fn()
        except Exception as e:
            if is_transient(e):
                self.failures += 1
                if self.state == "half_open" or self.failures >= self.failure_threshold:
                    self.opened_at = self.clock()      # Probeanfrage gescheitert — wieder open
            raise
        self.failures, self.opened_at = 0, None
        return result


# ---------- Anbieterkette und Ausfall-Policy ----------

class FailClosed(Exception):
    """Policy fail closed: lieber nichts als etwas Falsches. Der Text ist für den Nutzer."""


@dataclass
class FailurePolicy:
    mode: str                                   # closed | open | degrade
    fallback: Callable[[], Any] | None = None   # für degrade: Cache, Suche ohne KI, Bestseller, Mitarbeiter
    user_message: str = "Der Dienst ist vorübergehend nicht verfügbar, bitte versuchen Sie es in einer Minute erneut."


@dataclass
class Outcome:
    value: Any
    source: str                                 # Name des Anbieters | fail_open | degraded
    degraded: bool = False
    errors: list[str] = field(default_factory=list)


def call_with_fallback(chain: list[tuple[CircuitBreaker, Callable[[], Any]]],
                       policy: FailurePolicy,
                       retry_fn: Callable[[Callable[[], Any]], Any] = lambda f: f()) -> Outcome:
    """Probiert die Anbieter der Reihe nach, jeden über seinen eigenen Schutzschalter.
    Antwortet keiner, entscheidet die Policy des Features — eine Produktentscheidung, keine des Entwicklers."""
    errors: list[str] = []
    for breaker, fn in chain:
        try:
            return Outcome(retry_fn(lambda: breaker.call(fn)), breaker.name, errors=errors)
        except CircuitOpen:
            errors.append(f"{breaker.name}: circuit_open")
        except Exception as e:
            if not is_transient(e):
                raise                           # Fehler in unserer Anfrage: Ein Ersatz hilft nicht
            errors.append(f"{breaker.name}: {e}")
    if policy.mode == "closed":
        raise FailClosed(policy.user_message)
    if policy.mode == "open":
        return Outcome(None, "fail_open", True, errors)
    if policy.fallback is None:
        raise ValueError("degrade benötigt einen fallback")
    return Outcome(policy.fallback(), "degraded", True, errors)


# ---------- Idempotenz ----------

def idempotency_key(task_id: str, tool: str, args: dict) -> str:
    """Der Schlüssel wird aus Aufgabe und Argumenten abgeleitet, nicht für jeden Versuch neu erzeugt:
    Eine Wiederholung nach einem Timeout muss mit demselben Schlüssel kommen."""
    raw = task_id + "|" + tool + "|" + json.dumps(args, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class IdempotencyStore:
    """Ein erneuter Aufruf mit demselben Schlüssel liefert das gespeicherte Ergebnis, statt erneut abzubuchen.
    Die Lehrversion hält alles im Speicher unter einem Lock; im Projekt — eine Tabelle mit eindeutigem
    Schlüssel in derselben DB wie der Seiteneffekt oder der Idempotency-Key des Zahlungsanbieters."""

    def __init__(self):
        self._results: dict[str, Any] = {}
        self._lock = threading.Lock()

    def run(self, key: str, fn: Callable[[], Any]) -> tuple[Any, bool]:
        with self._lock:
            if key in self._results:
                return self._results[key], True          # replayed
            result = fn()                                # Fehler → Schlüssel wird nicht gespeichert, Wiederholung möglich
            self._results[key] = result
            return result, False
