"""Design decisions belong to the owner (owner requirement 2026-10-23).

When a task can be solved in materially different ways — a quick/temporary fix against a root fix, or a way that
changes the architecture, the data model, a dependency or a public interface — Jarvis never picks one. The Writer
stops and reports the options (`design_choices` in its report); Jarvis checks that every option is explained in
plain Turkish, sends them to the owner, records the owner's answer (core/planning.record_decision) and binds it into
the task's contract (planning.contract_for: "Owner decisions recorded for this task (binding)").

  validate()            deterministic: the explanation the owner reads must be complete and plain — every field
                        filled with real sentences, no code, file paths or commands, Turkish, bounded length;
                        a label like "1: hızlı ama geçici" is refused and the Writer rewrites it
  render()              the Telegram message: each option with what it does, what changes in the project (and
                        whether the architecture changes), its good side, its risk, what it means later, the effort;
                        Jarvis's recommendation last, which decides nothing
  to_decision()         the question in core/remote.answer_decision's form; a chosen number records that option's
                        full description, so the contract binds exactly what the owner read
  architecture_files()  a lock independent of any model: changes to architecture-level files (migrations,
                        dependency manifests, decision records, access rules...) need either the task card asking
                        for that area or a recorded owner decision for the task
"""
from __future__ import annotations
import fnmatch
import hashlib
import re
from typing import Optional

MAX_CHOICES = 3
MAX_REWRITES = 2
FIELDS = (("what", "Ne yapılıyor", 8), ("changes", "Projede ne değişiyor", 4), ("pros", "İyi tarafı", 4),
          ("cons", "Kötü tarafı / riski", 4), ("later", "Sonrası", 4))
EFFORT = {"small": "küçük", "medium": "orta", "large": "büyük"}
MAX_FIELD_CHARS = 450
UNDECIDED_NOTE = "design choice undecided by the owner"
DECIDED_MARK = "Owner decisions recorded for this task (binding)"
# Architecture-level areas (ProjectConfig.architecture_paths extends them per project). The key is the literal part
# that, appearing in an allowed path, shows the task's own scope deliberately includes that area.
DEFAULT_ARCHITECTURE_PATHS = ["**/migrations/**", "**/package.json", "package.json", "pnpm-lock.yaml",
                              "package-lock.json", "yarn.lock", "**/requirements*.txt", "requirements*.txt",
                              "pyproject.toml", "**/pyproject.toml", "docs/decisions/**", "**/adr/**",
                              "**/*RLS*", "**/*rls*"]

CHOICE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["question", "options", "recommendation"],
    "properties": {
        "question": {"type": "string"},
        "options": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["title", "what", "changes", "architecture_change", "pros", "cons", "later", "effort"],
            "properties": {"title": {"type": "string"}, "what": {"type": "string"}, "changes": {"type": "string"},
                           "architecture_change": {"type": "boolean"}, "pros": {"type": "string"},
                           "cons": {"type": "string"}, "later": {"type": "string"},
                           "effort": {"type": "string", "enum": list(EFFORT)}}}},
        "recommendation": {"type": "object", "additionalProperties": False, "required": ["option", "why"],
                           "properties": {"option": {"type": "integer"}, "why": {"type": "string"}}},
    },
}

_CODE = re.compile(r"```|`[^`]+`")
_PATH = re.compile(r"(?<![\w])(?:[\w.-]+/){2,}[\w.-]+|[A-Za-z]:\\|\b[\w-]+\.(?:ts|tsx|js|jsx|mjs|py|sql|json|ya?ml|"
                   r"toml|md|lock|css|html)\b")     # "A/B" or "ve/veya" is prose, not a path
_COMMAND = re.compile(r"(?:^|\s)(?:pnpm|npm|npx|yarn|git|pip|python|node|supabase|docker)\s+[\w:-]|(?:^|\s)--\w")
# (no IGNORECASE on the letters: case folding would let "ı"/"İ" match every plain i)
_TURKISH = re.compile(r"[çğıöşüÇĞİÖŞÜ]|\b(?:[Vv]e|[Bb]ir|[Bb]u|[Iİ]çin|[Ii]le|olarak|değil|daha|çok|gibi)\b")

REWRITE = ("Your design choices were not explained so that the owner can decide. Rewrite ONLY the `design_choices` "
           "of your report, changing no file: for every option fill every field with full, plain Turkish sentences "
           "a non-programmer understands (what is done, what changes in the project and whether the architecture "
           "changes, the good side, the risk, what it means later); no code, no file paths, no commands, no "
           "unexplained jargon (if a technical word is unavoidable, say in a few words what it means). "
           "Problems found: ")
REPORT_AS_CHOICE = ("Jarvis does not let a design choice be made without the owner. Your change contains one that "
                    "the owner has not decided: {what}. Do not extend or polish it. Report it in `design_choices`: "
                    "keeping this approach and solving the task without it (and any other real alternative) as "
                    "options, each explained in plain Turkish for a non-programmer, with your recommendation. The "
                    "owner decides; Jarvis then continues with the chosen option.")


def _words(s: str) -> int:
    return len(re.findall(r"\w+", s or ""))


def validate(choices: list) -> list[str]:
    """Why the owner could not decide from these explanations (empty = fine). Deterministic."""
    out = []
    if not isinstance(choices, list) or not choices:
        return ["no design choice reported"]
    if len(choices) > MAX_CHOICES:
        out.append(f"at most {MAX_CHOICES} decisions at a time")
    for qi, c in enumerate(choices[:MAX_CHOICES], 1):
        where = f"decision {qi}"
        if not isinstance(c, dict):
            out.append(f"{where}: not an object")
            continue
        q = str(c.get("question", ""))
        if _words(q) < 5:
            out.append(f"{where}: the question must be a full sentence")
        opts = c.get("options") or []
        if not isinstance(opts, list) or len(opts) < 2:
            out.append(f"{where}: at least two options are needed")
            opts = opts if isinstance(opts, list) else []
        if len(opts) > 4:
            out.append(f"{where}: at most four options")
        texts = [q]
        for oi, o in enumerate(opts, 1):
            w = f"{where}, option {oi}"
            if not isinstance(o, dict):
                out.append(f"{w}: not an object")
                continue
            if not 2 <= _words(o.get("title", "")) <= 12:
                out.append(f"{w}: the title must be a short name of a few words")
            for key, label, least in FIELDS:
                v = str(o.get(key, "") or "")
                texts.append(v)
                if _words(v) < least:
                    out.append(f"{w}: “{label}” is missing or too short (at least {least} words)")
                if len(v) > MAX_FIELD_CHARS:
                    out.append(f"{w}: “{label}” is too long (at most {MAX_FIELD_CHARS} characters)")
            if o.get("effort") not in EFFORT:
                out.append(f"{w}: effort must be small, medium or large")
            if not isinstance(o.get("architecture_change"), bool):
                out.append(f"{w}: say whether the architecture changes")
        rec = c.get("recommendation") or {}
        if not isinstance(rec, dict) or not isinstance(rec.get("option"), int) or \
                not 1 <= rec.get("option", 0) <= max(1, len(opts)) or _words(str(rec.get("why", ""))) < 4:
            out.append(f"{where}: the recommendation must name an option number and say why")
        else:
            texts.append(str(rec["why"]))
        blob = "\n".join(texts + [str(o.get("title", "")) for o in opts if isinstance(o, dict)])
        if _CODE.search(blob):
            out.append(f"{where}: contains code; explain in words")
        if _PATH.search(blob):
            out.append(f"{where}: contains file paths; describe the part of the project in words")
        if _COMMAND.search(blob):
            out.append(f"{where}: contains commands; describe what happens in words")
        if not _TURKISH.search(blob):
            out.append(f"{where}: must be written in Turkish")
    return out


def injection_in(choices: list) -> list[str]:
    """Locations of instruction-like text in the options (F-B1 detector): they reach the owner and, once chosen, the
    contract the next Writer reads, so a flagged option is never sent or bound."""
    from .injection import scan_json
    res = scan_json("design_choices", choices)
    return sorted({f"{f.source}:{f.location}" for f in res.flagged}) if res.suspected else []


def key_of(choice: dict) -> str:
    return hashlib.sha256(str(choice.get("question", "")).strip().encode("utf-8")).hexdigest()[:16]


def option_text(o: dict) -> str:
    """What is recorded when the owner picks this option: what they read, so the contract binds exactly that."""
    return (f"{o['title']}: {o['what']} Projede değişen: {o['changes']}"
            + (" (mimari değişiklik var)" if o.get("architecture_change") else ""))


def to_decision(choice: dict, task: str) -> dict:
    """The question in core/remote.answer_decision's form (NEEDS_DECISION `missing`)."""
    return {"task": task, "question": choice["question"], "key": key_of(choice), "kind": "design",
            "options": [{"text": option_text(o), "source": "Writer'ın sunduğu seçenekler", "topic": o["title"]}
                        for o in choice["options"]], "constraints": [], "choice": choice}


def render(choice: dict, task: str, title: str = "", position: Optional[tuple[int, int]] = None) -> list[str]:
    """The owner's message: every option explained, the recommendation last; decides nothing."""
    head = f"{task}" + (f" — {title}" if title else "")
    lines = [f"Patron, {head} adımında bir yol ayrımına gelindi. Ben seçmedim; kararı sana bırakıyorum."
             + (f" ({position[0]}/{position[1]}. karar)" if position and position[1] > 1 else ""),
             "", f"Soru: {choice['question']}"]
    for i, o in enumerate(choice["options"], 1):
        lines += ["", f"Seçenek {i} — {o['title']}",
                  f"• Ne yapılıyor: {o['what']}",
                  f"• Projede ne değişiyor: {o['changes']} "
                  + ("(Mimari değişiklik: VAR.)" if o.get("architecture_change") else "(Mimari değişiklik: yok.)"),
                  f"• İyi tarafı: {o['pros']}",
                  f"• Kötü tarafı / riski: {o['cons']}",
                  f"• Sonrası: {o['later']}",
                  f"• Zahmet: {EFFORT.get(o.get('effort'), o.get('effort'))}"]
    rec = choice.get("recommendation") or {}
    if rec.get("option"):
        lines += ["", f"Önerim: Seçenek {rec['option']} — {rec.get('why', '')}",
                  "Bu yalnız bir öneri; hiçbir şeyi başlatmaz, karar senin."]
    lines += ["", "Yanıt: seçeneğin numarasını yaz (örneğin “2”), kararını kendi cümlenle anlat ya da “beklet” de. "
                  "Kararını göreve bağlarım; başlamadan önce ayrıca onayını isterim."]
    return lines


def report_as_choice(what: list[str]) -> str:
    return REPORT_AS_CHOICE.format(what="; ".join(w[:300] for w in what)[:900])


def _key(glob: str) -> str:
    parts = [p for p in re.split(r"[/*]+", glob) if p and not set(p) <= {"."}]
    return (max(parts, key=len) if parts else glob).lower()


def architecture_files(changed: list[str], allowed_paths: list[str], scope: str,
                       extra: Optional[list[str]] = None) -> list[str]:
    """Changed files in architecture-level areas that neither the task's own scope asks for (an allowed path that
    names that area, or the file itself named in the task text) nor a recorded owner decision covers."""
    if DECIDED_MARK in (scope or ""):
        return []
    globs = DEFAULT_ARCHITECTURE_PATHS + list(extra or [])
    out = []
    for f in changed:
        hit = [g for g in globs if fnmatch.fnmatch(f, g) or fnmatch.fnmatch(f.lower(), g.lower())]
        if not hit:
            continue
        named = f in (scope or "") or any(_key(g) in p.lower() for g in hit for p in allowed_paths)
        if not named:
            out.append(f)
    return out
