"""Safe-step checkpoints: workspace archive + complete state snapshot."""

from __future__ import annotations

import copy
import hashlib
import os
import shutil
import tarfile
import uuid
from pathlib import Path
from typing import Any

from audit import AuditLog, now_iso
from sandbox import tree_manifest
from state_store import StateStore, atomic_write_json


class CheckpointError(RuntimeError):
    pass


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


class CheckpointManager:
    def __init__(self, state_dir: str | os.PathLike[str], workspace: str | os.PathLike[str]):
        self.state_dir = Path(state_dir).resolve()
        self.workspace = Path(workspace).resolve()
        self.dir = self.state_dir / "checkpoints"
        self.dir.mkdir(parents=True, exist_ok=True)

    def create(self, store: StateStore, reason: str, audit: AuditLog | None = None) -> dict[str, Any]:
        with store.lock:
            state = store.state
            seq = int(state.get("next_checkpoint_seq", 1))
            cid = f"ckpt-{seq:06d}"
            ws_path = self.dir / f"{cid}.workspace.tar.gz"
            snap_path = self.dir / f"{cid}.state.json"
            # Archive the workspace as files (relative POSIX names).
            manifest = tree_manifest(self.workspace)
            with tarfile.open(ws_path, "w:gz") as tf:
                for rel in sorted(manifest):
                    full = self.workspace / Path(rel)
                    tf.add(str(full), arcname=rel, recursive=False)
            ws_sha = _sha256_file(ws_path)
            created_at = now_iso()
            record_preview: dict[str, Any] = {
                "id": cid,
                "seq": seq,
                "reason": reason,
                "step": state.get("budget", {}).get("steps_used", 0),
                "steps_completed": len(state.get("steps", [])),
                "created_at": created_at,
                "workspace_archive": ws_path.name,
                "workspace_sha256": ws_sha,
                "workspace_fingerprint": state.get("workspace_fingerprint"),
                "snapshot_file": snap_path.name,
            }
            snapshot = copy.deepcopy(state)
            snapshot["next_checkpoint_seq"] = seq + 1
            snapshot["last_checkpoint_id"] = cid
            snapshot.setdefault("checkpoints", []).append(record_preview)
            atomic_write_json(snap_path, snapshot)
            record = dict(record_preview)
            record["snapshot_sha256"] = _sha256_file(snap_path)
            state.setdefault("checkpoints", []).append(record)
            state["next_checkpoint_seq"] = seq + 1
            state["last_checkpoint_id"] = cid
            store.save()
            if audit is not None:
                audit.append(
                    event="checkpoint_saved",
                    stage="checkpoint",
                    actor="harness",
                    rule="safe_step_boundary",
                    decision="allow",
                    details={
                        "checkpoint_id": cid,
                        "reason": reason,
                        "step": record["step"],
                        "steps_completed": record["steps_completed"],
                        "workspace_fingerprint": record["workspace_fingerprint"],
                        "snapshot_sha256": record["snapshot_sha256"],
                    },
                )
            return record

    def verify(self, record: dict[str, Any]) -> bool:
        ws_path = self.dir / record["workspace_archive"]
        snap_path = self.dir / record["snapshot_file"]
        if not ws_path.exists() or not snap_path.exists():
            return False
        if _sha256_file(ws_path) != record.get("workspace_sha256"):
            return False
        if "snapshot_sha256" in record and _sha256_file(snap_path) != record["snapshot_sha256"]:
            return False
        return True

    def get(self, store: StateStore, checkpoint_id: str) -> dict[str, Any]:
        for record in store.state.get("checkpoints", []):
            if record.get("id") == checkpoint_id:
                return record
        raise CheckpointError(f"checkpoint not found: {checkpoint_id}")

    def restore(
        self,
        checkpoint_id: str,
        store: StateStore,
        audit: AuditLog | None = None,
    ) -> dict[str, Any]:
        """Restore both workspace and recorded state from a checkpoint."""
        with store.lock:
            current = store.state
            record = self.get(store, checkpoint_id)
            if not self.verify(record):
                raise CheckpointError(f"checkpoint failed integrity check: {checkpoint_id}")
            ws_path = self.dir / record["workspace_archive"]
            snap_path = self.dir / record["snapshot_file"]
            restored = __import__("json").loads(snap_path.read_text(encoding="utf-8"))
            # Never allow checkpoint files to be overwritten after a restore.
            restored["next_checkpoint_seq"] = max(
                int(restored.get("next_checkpoint_seq", 1)),
                int(current.get("next_checkpoint_seq", 1)),
            )
            tmp = self.dir / f".restore-{uuid.uuid4().hex[:8]}"
            tmp.mkdir(parents=True, exist_ok=False)
            try:
                with tarfile.open(ws_path, "r:gz") as tf:
                    members = tf.getmembers()
                    for member in members:
                        name = member.name.replace("\\", "/")
                        if name.startswith("/") or ".." in Path(name).parts:
                            raise CheckpointError(f"unsafe archive member: {member.name}")
                    tf.extractall(tmp, filter="data")
                if self.workspace.exists():
                    shutil.rmtree(self.workspace)
                os.replace(tmp, self.workspace)
            finally:
                if tmp.exists():
                    shutil.rmtree(tmp, ignore_errors=True)
            store.replace(restored)
            if audit is not None:
                audit.append(
                    event="checkpoint_restored",
                    stage="checkpoint",
                    actor="operator",
                    rule="explicit_checkpoint_restore",
                    decision="allow",
                    details={
                        "checkpoint_id": checkpoint_id,
                        "workspace_fingerprint": restored.get("workspace_fingerprint"),
                        "steps_used": restored.get("budget", {}).get("steps_used", 0),
                    },
                )
            return record
