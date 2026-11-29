"""Builds bounded, read-only project context for the Claude status reviewer.

Repository documents are untrusted data: each is wrapped in an
<untrusted_data> block and closing-tag lookalikes are neutralised so the
content cannot break out of its block.
"""
from __future__ import annotations
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import ProjectConfig
from .redact import redact


@dataclass
class ContextBundle:
    blocks: list[tuple[str, str]] = field(default_factory=list)  # (source, text)
    missing: list[str] = field(default_factory=list)

    def render(self) -> str:
        return "\n\n".join(wrap_untrusted(src, txt) for src, txt in self.blocks)


def wrap_untrusted(source: str, text: str) -> str:
    safe = re.sub(r"(?i)</?\s*untrusted_data", "[tag-removed]", redact(text))
    return f'<untrusted_data source="{source}">\n{safe}\n</untrusted_data>'


def _read(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace")


def extract_task_section(doc: str, task_id: str, heading_prefix: str = "## ", max_chars: int = 16_000) -> str | None:
    """Return the section whose heading starts with `<prefix><task_id>` up to the next heading of that level."""
    pattern = re.compile(rf"^{re.escape(heading_prefix)}{re.escape(task_id)}\b.*$", re.MULTILINE)
    m = pattern.search(doc)
    if not m:
        return None
    nxt = re.compile(rf"^{re.escape(heading_prefix)}\S", re.MULTILINE).search(doc, m.end())
    section = doc[m.start(): nxt.start() if nxt else len(doc)].strip()
    return section[:max_chars]


def previous_task_id(task_id: str) -> str | None:
    m = re.match(r"^(.*?)(\d+)$", task_id)
    if not m or int(m.group(2)) == 0:
        return None
    width = len(m.group(2))
    return f"{m.group(1)}{int(m.group(2)) - 1:0{width}d}"


def build_context(cfg: ProjectConfig) -> ContextBundle:
    bundle = ContextBundle()
    repo = cfg.repo_path

    # Jarvis-side human-approved context (handoff contract etc.)
    if cfg.context_dir.is_dir():
        for md in sorted(cfg.context_dir.glob("*.md")):
            text = _read(md)
            if text and "<!-- TEMPLATE: not filled -->" not in text:
                bundle.blocks.append((f"jarvis:{md.name}", text[: cfg.context.max_section_chars]))
            else:
                bundle.missing.append(f"jarvis:{md.name} (doldurulmamış)")

    plan = _read(repo / cfg.context.build_plan) if cfg.context.build_plan else None
    if not cfg.context.build_plan:
        bundle.missing.append("build_plan (not configured)")
    elif plan is None:
        bundle.missing.append(cfg.context.build_plan)
    else:
        for tid in filter(None, [previous_task_id(cfg.current_task) if cfg.current_task else None,
                                 cfg.current_task]):
            sec = extract_task_section(plan, tid, cfg.context.task_heading_prefix, cfg.context.max_section_chars)
            if sec:
                bundle.blocks.append((f"{cfg.context.build_plan}#{tid}", sec))
            else:
                bundle.missing.append(f"{cfg.context.build_plan}#{tid}")

    if cfg.context.adr_index:
        adr = _read(repo / cfg.context.adr_index)
        if adr:
            bundle.blocks.append((cfg.context.adr_index, adr[: cfg.context.max_section_chars]))
        else:
            bundle.missing.append(cfg.context.adr_index)

    if cfg.context.issue_log:
        log = _read(repo / cfg.context.issue_log)
        if log:
            bundle.blocks.append((f"{cfg.context.issue_log} (tail)", log[-cfg.context.issue_log_tail_chars:]))
        else:
            bundle.missing.append(cfg.context.issue_log)

    return bundle


def file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()
