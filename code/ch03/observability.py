"""Kapitel 3. Observability: Metriken, die klassisches Monitoring nicht sieht.

Ohne externe Abhängigkeiten. HTTP 200 OK sagt nichts darüber, ob der Agent in einer Schleife hängt,
Unsinn geantwortet oder das Budget verbrannt hat. Fünf Agenten-Metriken:
  1. Erfolgsquote der Aufrufe pro Werkzeug (inklusive «stiller» leerer Antworten) und p95;
  2. semantische Schleifen — Nähe aufeinanderfolgender Aufrufe im Embedding-Raum;
  3. Kontextauslastung und Häufigkeit der Kompaktierung (Compaction);
  4. Qualität der Werkzeugauswahl — auf einem gelabelten Datensatz;
  5. Kosten der gesamten Aufgabe (Cost per Task), inklusive versteckter Reasoning-Token.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Callable

# ---------- 5. Kosten pro Aufgabe ----------


@dataclass(frozen=True)
class Price:
    input: float                          # $ pro 1M Eingabetoken
    output: float                         # $ pro 1M Ausgabetoken; Reasoning wird genauso abgerechnet
    cache_read: float = 0.0


@dataclass
class Usage:
    input_tokens: int = 0                 # ohne gecachte
    cached_tokens: int = 0
    visible_output_tokens: int = 0        # Antworttext und Werkzeugaufrufe
    reasoning_tokens: int = 0             # verstecktes Reasoning: in der Antwort unsichtbar, auf der Rechnung sichtbar

# Achtung: Anbieter liefern usage unterschiedlich. Mancherorts ist Reasoning bereits in output_tokens enthalten
# und kommt als separate Aufschlüsselung — dann visible = output − reasoning, sonst zählen Sie doppelt.


@dataclass
class TaskMeter:
    task_id: str
    price: Price
    llm_calls: int = 0
    retries: int = 0
    tool_cost: float = 0.0
    usage: Usage = field(default_factory=Usage)

    def record_llm(self, u: Usage, retry: bool = False) -> None:
        self.llm_calls += 1
        self.retries += int(retry)
        self.usage.input_tokens += u.input_tokens
        self.usage.cached_tokens += u.cached_tokens
        self.usage.visible_output_tokens += u.visible_output_tokens
        self.usage.reasoning_tokens += u.reasoning_tokens

    def record_tool(self, cost_usd: float) -> None:
        self.tool_cost += cost_usd        # kostenpflichtige APIs: Suche, Geocoder, SMS

    def _llm_cost(self, output_tokens: int) -> float:
        u, p = self.usage, self.price
        return (u.input_tokens * p.input + u.cached_tokens * p.cache_read
                + output_tokens * p.output) / 1_000_000

    @property
    def cost(self) -> float:
        """Was die Aufgabe tatsächlich kostet: alle Aufrufe, Wiederholungen, Reasoning und kostenpflichtige Werkzeuge."""
        return self._llm_cost(self.usage.visible_output_tokens + self.usage.reasoning_tokens) \
            + self.tool_cost

    @property
    def naive_cost(self) -> float:
        """Was ein Tracing anzeigt, das nur sichtbare Token zählt."""
        return self._llm_cost(self.usage.visible_output_tokens) + self.tool_cost


def reconcile(traced_usd: float, invoiced_usd: float, tolerance: float = 0.1) -> bool:
    """Abgleich des Tracings mit der Rechnung des Anbieters. Abweichung über Toleranz — suchen Sie, was Sie nicht zählen."""
    if invoiced_usd == 0:
        return traced_usd == 0
    return abs(traced_usd - invoiced_usd) / invoiced_usd <= tolerance


# ---------- 1. Erfolgsquote der Werkzeuge ----------

def p95(values: list[float]) -> float:
    s = sorted(values)
    return s[max(0, math.ceil(0.95 * len(s)) - 1)] if s else 0.0    # Nearest-Rank


class ToolStats:
    def __init__(self):
        self._calls: dict[str, list[tuple[bool, bool, float]]] = defaultdict(list)

    def record(self, tool: str, ok: bool, latency_ms: float, empty: bool = False) -> None:
        self._calls[tool].append((ok, empty, latency_ms))

    def report(self) -> dict[str, dict[str, float]]:
        out = {}
        for tool, calls in self._calls.items():
            n = len(calls)
            out[tool] = {
                "calls": n,
                "error_rate": sum(not ok for ok, _, _ in calls) / n,
                "empty_rate": sum(ok and empty for ok, empty, _ in calls) / n,   # stille Degradierung
                "success_rate": sum(ok and not empty for ok, empty, _ in calls) / n,
                "p95_ms": p95([ms for _, _, ms in calls]),
            }
        return out


# ---------- 2. Semantische Schleifen ----------

def trigram_embed(text: str) -> Counter:
    """Lehr-«Embedding»: Bag of Character-Trigrams. Im Projekt — ein Embedding-Modell."""
    t = " " + " ".join(text.lower().split()) + " "
    return Counter(t[i:i + 3] for i in range(len(t) - 2))


def cosine(a: Counter, b: Counter) -> float:
    dot = sum(a[k] * b[k] for k in a.keys() & b.keys())
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0


class SemanticLoopDetector:
    """Erkennt einen Agenten, der die Formulierung leicht ändert und im Kreis läuft.

    Exakte Wiederholungen fängt die Barriere aus Kapitel 1 (identischer Aufrufschlüssel). Hier geht es
    um Umformulierungen: Sind `window` aufeinanderfolgende Aufrufpaare ähnlicher als der Schwellenwert,
    ist das eine Schleife. Der Schwellenwert wird auf echten Traces kalibriert.
    """

    def __init__(self, embed: Callable[[str], Counter] = trigram_embed,
                 threshold: float = 0.65, window: int = 2):
        self.embed, self.threshold, self.window = embed, threshold, window
        self._prev: Counter | None = None
        self._streak = 0

    def observe(self, call_text: str) -> bool:
        v = self.embed(call_text)
        if self._prev is not None and cosine(self._prev, v) >= self.threshold:
            self._streak += 1
        else:
            self._streak = 0
        self._prev = v
        return self._streak >= self.window


# ---------- 3. Kontext und Kompaktierung ----------

class ContextStats:
    """Zu häufige Kompaktierung — Risiko, eine Anweisung zu verlieren (Fall OpenClaw).
    Zu seltene bei niedriger Auslastung — man zahlt für Reserve oder für langen Kontext."""

    def __init__(self, max_compaction_rate: float = 0.2, min_peak_utilization: float = 0.3):
        self.max_compaction_rate, self.min_peak_utilization = max_compaction_rate, min_peak_utilization
        self.turns = self.compactions = 0
        self.utilization: list[float] = []

    def record_turn(self, used_tokens: int, window_tokens: int, compacted: bool = False) -> None:
        self.turns += 1
        self.compactions += int(compacted)
        self.utilization.append(used_tokens / window_tokens)

    @property
    def compaction_rate(self) -> float:
        return self.compactions / self.turns if self.turns else 0.0

    def alerts(self) -> list[str]:
        out = []
        if self.compaction_rate > self.max_compaction_rate:
            out.append("compaction_rate_high")
        if self.utilization and max(self.utilization) < self.min_peak_utilization:
            out.append("context_oversized")
        return out


# ---------- 4. Qualität der Werkzeugauswahl ----------

def tool_selection_accuracy(cases: list[tuple[str, str]],
                            choose: Callable[[str], str]) -> tuple[float, list[tuple[str, str, str]]]:
    """Lauf über einen gelabelten Datensatz «Anfrage → richtiges Werkzeug». Liefert Genauigkeit und Fehler.
    In der Produktion kommen ein LLM-Judge auf einer Stichprobe von Traces und Nutzerfeedback hinzu."""
    mistakes = []
    for query, expected in cases:
        got = choose(query)
        if got != expected:
            mistakes.append((query, expected, got))
    return (1 - len(mistakes) / len(cases) if cases else 0.0), mistakes
