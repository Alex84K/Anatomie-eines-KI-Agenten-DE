"""Kapitel 3. Sicherheit: gestaffelte Verteidigung (Defense in Depth).

Ohne externe Abhängigkeiten. Drei Schutzebenen, die alle AUSSERHALB des Modells leben — im Code:
  1. Eingabe: mehrere Klassifikatoren parallel, jeder mit eigenem Schwellenwert;
  2. Inhalt: Prüfung der Dokumente der Wissensbasis bei der Indexierung,
     das Urteil ist an den Hash des Inhalts gebunden (Dokument geändert — erneut prüfen);
  3. Ausgabe und Aktionen: Canary-Token, Maskierung von PII und ein Aktions-Gateway
     (Allow-List + Bestätigung durch einen Menschen über einen separaten Kanal).

Klassifikatoren und Scanner werden als Funktionen angebunden: im Projekt sind das Llama Guard /
Prompt Guard, ein feinabgestimmter DeBERTa-Klassifikator für Injections, die Moderation des Anbieters usw.
"""
from __future__ import annotations

import hashlib
import re
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any, Callable

# ---------- Ebene 1. Eingabesicherheit ----------

Classifier = Callable[[str], float]       # Wahrscheinlichkeit eines Angriffs, 0..1

_executor = ThreadPoolExecutor(max_workers=8)


@dataclass
class GuardVerdict:
    allowed: bool
    reason: str                           # ok | blocked:<Klassifikator> | guard_unavailable | degraded
    scores: dict[str, float] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


class InputGuard:
    """Führt die Klassifikatoren parallel aus und blockiert, sobald einer über seinem Schwellenwert liegt.

    Schwellenwerte werden auf Daten der Domäne und in den Zielsprachen kalibriert: Ein englischer
    Klassifikator kann eine deutsche Injection übersehen. Was passiert, wenn ein Klassifikator ausfällt
    oder zu langsam ist, ist eine Produktentscheidung: fail_closed=True blockiert die Anfrage,
    False lässt sie mit der Markierung degraded durch.
    """

    def __init__(self, classifiers: dict[str, tuple[Classifier, float]],
                 fail_closed: bool = True, timeout_s: float = 0.5):
        self.classifiers, self.fail_closed, self.timeout_s = classifiers, fail_closed, timeout_s

    def check(self, text: str) -> GuardVerdict:
        futures = {name: _executor.submit(fn, text) for name, (fn, _) in self.classifiers.items()}
        deadline = time.monotonic() + self.timeout_s
        scores: dict[str, float] = {}
        errors: list[str] = []
        for name, fut in futures.items():
            try:
                scores[name] = fut.result(timeout=max(0.0, deadline - time.monotonic()))
            except FutureTimeout:
                errors.append(f"{name}: timeout")
            except Exception as e:        # Klassifikator abgestürzt — kein Grund, selbst abzustürzen
                errors.append(f"{name}: {type(e).__name__}")

        for name, score in scores.items():
            if score >= self.classifiers[name][1]:
                return GuardVerdict(False, f"blocked:{name}", scores, errors)
        if errors:
            if self.fail_closed:
                return GuardVerdict(False, "guard_unavailable", scores, errors)
            return GuardVerdict(True, "degraded", scores, errors)
        return GuardVerdict(True, "ok", scores, errors)


# ---------- Ebene 2. Integrität der Inhalte (Indirect Injection) ----------

class ContentIntegrity:
    """Prüft Dokumente bei der Indexierung und merkt sich das Urteil anhand des Inhalts-Hashes.

    Vertrauen gilt einer Version des Dokuments, nicht seiner ID: Ein Manager ändert die FAQ —
    der Text hat einen neuen Hash, und solange der Scanner ihn nicht geprüft hat,
    gelangt das Dokument nicht in den Kontext.
    """

    def __init__(self, scanner: Callable[[str], bool]):   # True = Dokument ist sauber
        self.scanner = scanner
        self._verdicts: dict[str, bool] = {}
        self.scans = 0

    @staticmethod
    def digest(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def index(self, text: str) -> bool:
        h = self.digest(text)
        if h not in self._verdicts:       # jede Version wird nur einmal gescannt
            self.scans += 1
            self._verdicts[h] = bool(self.scanner(text))
        return self._verdicts[h]

    def is_trusted(self, text: str) -> bool:
        return self._verdicts.get(self.digest(text)) is True   # unbekannte Version — kein Vertrauen

    def filter(self, docs: list[str]) -> list[str]:
        return [d for d in docs if self.is_trusted(d)]


# ---------- Ebene 3a. Ausgabesicherheit: Canary und PII ----------

def luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
# Lehrbeispiel: deutsche Mobilnummern (+49 / 015x–017x). Im Projekt — eine Bibliothek wie phonenumbers.
_PHONE = re.compile(r"(?:\+49\s?|\b0)1[5-7]\d[\s/-]?\d{3,4}[\s/-]?\d{3,4}\b")
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")


@dataclass
class OutputVerdict:
    allowed: bool
    text: str                             # was dem Nutzer gezeigt werden darf
    findings: list[str] = field(default_factory=list)


class OutputGuard:
    """Blockiert Antworten mit Canary-Token (Leck des Systemprompts) und maskiert PII."""

    def __init__(self, canary: str):
        self.canary = canary

    def check(self, text: str) -> OutputVerdict:
        if self.canary in text:
            return OutputVerdict(False, "Auf diese Anfrage kann ich nicht antworten.", ["canary"])
        findings: list[str] = []

        def card(m: re.Match) -> str:
            digits = re.sub(r"\D", "", m[0])
            if luhn_ok(digits):           # ohne Luhn-Prüfung würden Bestellnummern maskiert
                findings.append("card")
                return "[Karte verborgen]"
            return m[0]

        def mask(kind: str, label: str) -> Callable[[re.Match], str]:
            def repl(m: re.Match) -> str:
                findings.append(kind)
                return label
            return repl

        text = _CARD.sub(card, text)
        text = _PHONE.sub(mask("phone", "[Telefon verborgen]"), text)
        text = _EMAIL.sub(mask("email", "[E-Mail verborgen]"), text)
        return OutputVerdict(True, text, findings)


# ---------- Ebene 3b. Aktions-Gateway: Allow-List + externer HITL ----------

class ActionDenied(Exception):
    """Aktion vom Gateway verweigert. Der Text ist eine Anweisung an das Modell, kein Stacktrace."""


@dataclass(frozen=True)
class ActionRule:
    tool: str
    mode: str = "allow"                   # allow | approve | deny
    approve_if: Callable[[dict], bool] | None = None   # allow, aber unter Bedingung mit Bestätigung


Approver = Callable[[str, dict], bool]    # separater Kanal: Push an den Manager, Ticket, Button im Admin-Panel


class ActionGate:
    """Proxy zwischen Agent und Werkzeugen.

    Lebt außerhalb des Agenten: Das Modell kann ihn nicht «überreden», und Kompaktierung kann ihn
    nicht «vergessen». Alles, was nicht auf der Allow-List steht, ist verboten.
    Jede Entscheidung wird ins Audit-Log geschrieben.
    """

    def __init__(self, rules: list[ActionRule], approver: Approver):
        self.rules = {r.tool: r for r in rules}
        self.approver = approver
        self.audit: list[dict[str, Any]] = []

    def authorize(self, tool: str, args: dict) -> str:
        rule = self.rules.get(tool)
        if rule is None:
            decision = "deny:not_in_allowlist"
        elif rule.mode == "deny":
            decision = "deny:forbidden"
        elif rule.mode == "approve" or (rule.approve_if and rule.approve_if(args)):
            decision = "allow:approved" if self.approver(tool, args) else "deny:rejected_by_human"
        else:
            decision = "allow"
        self.audit.append({"tool": tool, "args": args, "decision": decision})
        return decision

    def call(self, tool: str, args: dict, fn: Callable[..., Any]) -> Any:
        decision = self.authorize(tool, args)
        if decision.startswith("deny"):
            raise ActionDenied(f"Aktion {tool} ist verboten ({decision.split(':', 1)[1]}). "
                               "Versuche nicht, sie auf anderem Weg auszuführen; informiere den Nutzer.")
        return fn(**args)
