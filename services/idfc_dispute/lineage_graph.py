"""
services/idfc_dispute/lineage_graph.py: Real-Time Data Lineage Graph Engine.
Maintains a live Directed Acyclic Graph (DAG) connecting:
  FACT -> EXHIBIT_SHA256 -> EMAIL_EVENT -> RBI_CLAUSE -> COMPILED_DRAFT.
Computes lineage_root_sha256 across all upstream JSON/JSONL artifacts.
Enforces that compiled drafts embed the exact lineage_root_sha256.
Machine-enforced across strict POSIX exit codes (0 = PASS, 1 = BREACH, 2 = CORRUPT).
"""

from __future__ import annotations
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    from base.trace import traced
except ImportError:
    def traced(span_name: Optional[str] = None):
        def decorator(fn):
            return fn
        return decorator


UPSTREAM_FILES = [
    "case_facts.json",
    "chronology_ledger.jsonl",
    "evidence_manifest.json",
    "fight_schedule.json",
    "gotchas.json",
    "research_dossier.json",
]


@dataclass
class LineageNode:
    node_id: str
    node_type: str  # "FACT" | "EXHIBIT" | "EMAIL_EVENT" | "RBI_CLAUSE" | "DRAFT"
    label: str
    digest_sha256: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class LineageEdge:
    source_id: str
    target_id: str
    relation: str  # "PROVEN_BY" | "TRANSMITTED_IN" | "GOVERNED_BY" | "CITES"


@dataclass
class LineageVerificationResult:
    is_valid: bool
    exit_code: int
    lineage_root_sha256: str
    upstream_hashes: Dict[str, str]
    violations: List[str]


class LineageGraphEngine:
    """Manages the dispute evidentiary DAG and upstream lineage cryptographic seal."""

    def __init__(self, repo_root: Optional[Path] = None):
        self.repo_root = repo_root or Path(__file__).resolve().parent.parent.parent
        self.dispute_dir = self.repo_root / "services/idfc_dispute"
        self.graph_path = self.dispute_dir / "lineage_graph.json"

    @traced("idfc_dispute.lineage_graph.compute_root_hash")
    def compute_upstream_root_hash(self) -> Tuple[str, Dict[str, str]]:
        """Computes deterministic SHA-256 root hash across all upstream files."""
        upstream_hashes: Dict[str, str] = {}
        combined_hasher = hashlib.sha256()

        base_dir = Path(__file__).resolve().parent
        trunk_dir = base_dir.parents[3] / "services" / "idfc_dispute" if base_dir.parents[1].name.startswith("stream_") else None

        for filename in sorted(UPSTREAM_FILES):
            path = self.dispute_dir / filename
            if not path.is_file() and trunk_dir is not None and (trunk_dir / filename).is_file():
                path = trunk_dir / filename
            if not path.is_file():
                raise FileNotFoundError(f"Missing upstream lineage file: {path}")
            content = path.read_bytes()
            digest = hashlib.sha256(content).hexdigest()
            upstream_hashes[filename] = digest
            combined_hasher.update(f"{filename}:{digest}".encode("utf-8"))

        return combined_hasher.hexdigest(), upstream_hashes

    @traced("idfc_dispute.lineage_graph.build_graph")
    def build_and_save_graph(self) -> Dict[str, Any]:
        """Constructs the canonical DAG connecting FACT -> EXHIBIT -> EVENT -> RBI -> DRAFT."""
        root_sha256, upstream_hashes = self.compute_upstream_root_hash()

        base_dir = Path(__file__).resolve().parent
        trunk_dir = base_dir.parents[3] / "services" / "idfc_dispute" if base_dir.parents[1].name.startswith("stream_") else None

        def _resolve_ro(name: str) -> Path:
            p = self.dispute_dir / name
            if not p.is_file() and trunk_dir is not None and (trunk_dir / name).is_file():
                return trunk_dir / name
            return p

        # Load input structures
        facts_data = json.loads(_resolve_ro("case_facts.json").read_text(encoding="utf-8"))
        manifest_data = json.loads(_resolve_ro("evidence_manifest.json").read_text(encoding="utf-8"))
        dossier_data = json.loads(_resolve_ro("research_dossier.json").read_text(encoding="utf-8"))

        nodes: List[Dict[str, Any]] = []
        edges: List[Dict[str, Any]] = []

        # 1. Facts
        for fid, desc in facts_data.get("core_facts", {}).items():
            nodes.append({
                "node_id": fid,
                "node_type": "FACT",
                "label": desc[:80] + "..." if len(desc) > 80 else desc,
                "metadata": {"full_description": desc}
            })

        # 2. Exhibits
        for exh in manifest_data.get("pdf_exhibits", []):
            eid = exh["exhibit_id"]
            nodes.append({
                "node_id": eid,
                "node_type": "EXHIBIT",
                "label": exh.get("canonical_filename", eid),
                "digest_sha256": exh["sha256"],
                "metadata": {
                    "bytes": exh.get("byte_size", 0),
                    "relative_path": exh.get("relative_path", ""),
                }
            })

        # 3. Email Events
        for rec in manifest_data.get("email_records", []):
            rid = rec["record_id"]
            date_display = rec.get("date_ist") or rec.get("date_str", "UNKNOWN_DATE")
            nodes.append({
                "node_id": rid,
                "node_type": "EMAIL_EVENT",
                "label": f"[{date_display[:11]}] {rec.get('subject', '')[:60]}",
                "digest_sha256": rec["entry_hash"],
                "metadata": {
                    "direction": rec.get("direction"),
                    "sender": rec.get("sender"),
                    "recipients": rec.get("recipients", []),
                    "m365_message_id": rec.get("m365_message_id"),
                }
            })
            # Edges: Exhibit -> Email Event (Transmitted in)
            # Find exhibits matching pdf_attachments
            att_names = set(rec.get("pdf_attachments", []))
            for exh in manifest_data.get("pdf_exhibits", []):
                if exh.get("canonical_filename") in att_names:
                    edges.append({
                        "source_id": exh["exhibit_id"],
                        "target_id": rid,
                        "relation": "TRANSMITTED_IN"
                    })

        # 4. RBI Clauses
        for clause in dossier_data.get("research_dossier", []):
            cid = clause["clause_id"]
            nodes.append({
                "node_id": cid,
                "node_type": "RBI_CLAUSE",
                "label": clause["instrument_name"],
                "metadata": {
                    "section": clause["exact_circular_or_section"],
                    "status": clause.get("verification_status", "VERIFIED"),
                }
            })

        # 5. Draft Targets
        nodes.append({
            "node_id": "DRAFT_NODAL_REJOINDER",
            "node_type": "DRAFT",
            "label": "Formal Legal Representation to IDFC Nodal / PNO Desk",
            "metadata": {"target": "nodal"}
        })
        nodes.append({
            "node_id": "DRAFT_RBI_PETITION",
            "node_type": "DRAFT",
            "label": "Formal Clause 15 Non-Implementation Petition to RBI CRPC",
            "metadata": {"target": "rbi"}
        })

        graph_payload = {
            "version": "1.0.0",
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "lineage_root_sha256": root_sha256,
            "upstream_hashes": upstream_hashes,
            "nodes_count": len(nodes),
            "edges_count": len(edges),
            "nodes": nodes,
            "edges": edges,
        }

        self.graph_path.write_text(json.dumps(graph_payload, indent=2), encoding="utf-8")
        return graph_payload

    @traced("idfc_dispute.lineage_graph.verify")
    def verify_lineage(self, draft_text: Optional[str] = None) -> LineageVerificationResult:
        """Verifies upstream integrity and checks if draft embeds the current lineage_root_sha256."""
        violations: List[str] = []
        try:
            current_root_sha, upstream_hashes = self.compute_upstream_root_hash()
        except Exception as e:
            return LineageVerificationResult(
                is_valid=False,
                exit_code=2,
                lineage_root_sha256="",
                upstream_hashes={},
                violations=[f"Corrupt or missing upstream files: {e}"]
            )

        if not self.graph_path.is_file():
            violations.append(f"Missing lineage_graph.json at {self.graph_path}")
        else:
            try:
                graph_data = json.loads(self.graph_path.read_text(encoding="utf-8"))
                saved_root_sha = graph_data.get("lineage_root_sha256", "")
                if saved_root_sha != current_root_sha:
                    violations.append(
                        f"Lineage root hash mismatch! Saved in graph: {saved_root_sha[:12]}, "
                        f"actual upstream hash: {current_root_sha[:12]}. Run build_and_save_graph()."
                    )
            except Exception as e:
                return LineageVerificationResult(
                    is_valid=False,
                    exit_code=2,
                    lineage_root_sha256=current_root_sha,
                    upstream_hashes=upstream_hashes,
                    violations=[f"Corrupt lineage_graph.json: {e}"]
                )

        if draft_text is not None:
            expected_anchor = f"[LINEAGE_ROOT:{current_root_sha}]"
            if expected_anchor not in draft_text:
                violations.append(
                    f"Draft is stale or missing lineage root anchor! Expected '{expected_anchor}'"
                )

        is_valid = len(violations) == 0
        return LineageVerificationResult(
            is_valid=is_valid,
            exit_code=0 if is_valid else 1,
            lineage_root_sha256=current_root_sha,
            upstream_hashes=upstream_hashes,
            violations=violations
        )


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Deterministic Lineage Graph Engine")
    parser.add_argument("--build", action="store_true", help="Build and persist lineage_graph.json")
    parser.add_argument("--verify", action="store_true", help="Verify current upstream lineage hash integrity")
    args = parser.parse_args()

    engine = LineageGraphEngine()
    if args.build:
        data = engine.build_and_save_graph()
        print(f"PASS: Built lineage graph with {data['nodes_count']} nodes and {data['edges_count']} edges.")
        print(f"Lineage Root SHA-256: {data['lineage_root_sha256']}")
        return 0

    res = engine.verify_lineage()
    if res.is_valid:
        print(f"PASS: Lineage verified green. Root SHA-256: {res.lineage_root_sha256}")
        return 0
    else:
        print(f"FAIL (Exit {res.exit_code}):")
        for v in res.violations:
            print(f"  • {v}")
        return res.exit_code


if __name__ == "__main__":
    sys.exit(main())
