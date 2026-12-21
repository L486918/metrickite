"""Owner-local, versioned managed files. Names are labels, never filesystem paths."""

import base64
import binascii
from datetime import datetime, timezone
import hashlib
import json

from metrickite.errors import StructuredQueryError

SCHEMA = """
CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT PRIMARY KEY,
    trace_id TEXT REFERENCES traces(trace_id),
    call_id TEXT REFERENCES calls(call_id),
    details TEXT NOT NULL,
    digest TEXT NOT NULL,
    content BLOB
);
CREATE INDEX IF NOT EXISTS artifact_trace ON artifacts(trace_id);
"""
CHUNK = 256 * 1024


def check(policy):
    if policy.artifacts != "raw" or policy.results != "raw":
        raise StructuredQueryError("ACCESS_DENIED", "Artifact access disabled for this scope.")


def save(db, policy, tid, data, call_id=None, content=None):
    from metrickite.tracing.events import utc
    check(policy)
    info = dict(data)
    try:
        if content is None:
            content = base64.b64decode(info.pop("content_base64"), validate=True)
        if info.get("expires_at"):
            info["expires_at"] = utc(info["expires_at"])
        if (set(info) - {"artifact_id", "name", "version", "kind", "frame_ref_id", "expires_at"}
                or not all(isinstance(v, str) and v.strip() for v in info.values())
                or not {"artifact_id", "name", "version"} <= info.keys()
                or info.get("kind") not in ("csv", "excel", "html", "chart")
                or not content):
            raise ValueError
    except (KeyError, TypeError, ValueError, binascii.Error) as exc:
        raise StructuredQueryError("INVALID_ARTIFACT", "Provide ID, name, version, kind and base64 content.") from exc
    aid = info["artifact_id"]
    digest = hashlib.sha256(content).hexdigest()
    if db.execute("SELECT 1 FROM artifacts WHERE artifact_id=?", (aid,)).fetchone():
        raise StructuredQueryError("ARTIFACT_CONFLICT", "Use a new ID for a new artifact version.")
    info.update(created_at=datetime.now(timezone.utc).isoformat(), managed_ref="artifact:" + aid, size_bytes=len(content))
    db.execute("INSERT INTO artifacts VALUES (?,?,?,?,?,?)",
               (aid, tid, call_id, json.dumps(info), digest, content))
    return {"artifact_id": aid}


def inspect(db, policy, tid, artifact_id=None, offset=0, download=False):
    check(policy)
    if offset < 0 or (download and not artifact_id):
        raise StructuredQueryError("INVALID_ARTIFACT", "Download one artifact at a nonnegative byte offset.")
    items = []
    for row in db.execute("""SELECT * FROM artifacts WHERE trace_id IS ? AND (? IS NULL OR artifact_id=?)
                             ORDER BY rowid""", (tid, artifact_id, artifact_id)):
        info, content = json.loads(row["details"]), row["content"]
        status = "available"
        if info.get("expires_at") and info["expires_at"] <= datetime.now(timezone.utc).isoformat():
            status = "expired"
        elif content is None:
            status = "missing"
        elif hashlib.sha256(content).hexdigest() != row["digest"]:
            status = "changed"
        info.update(status=status, trace_id=tid, call_id=row["call_id"], sha256=row["digest"])
        if download and status == "available":
            info["content_base64"] = base64.b64encode(content[offset:offset+CHUNK]).decode()
            info["next_offset"] = offset + CHUNK if offset + CHUNK < len(content) else None
        items.append(info)
    if artifact_id and not items:
        raise StructuredQueryError("ARTIFACT_NOT_FOUND", "Artifact unavailable.")
    return {"artifacts": items}


def validate_location(info, binding):
    coordinates = {"excel": ({"sheet", "cell"},), "csv": ({"row_id", "field"},),
                   "chart": ({"chart_id", "series", "point"},), "html": ({"element_id"}, {"evidence_id"})}
    loc = binding.get("location")
    if (not isinstance(loc, dict) or not any(fields <= loc.keys() for fields in coordinates[info["kind"]])
            or binding.get("artifact_version", info["version"]) != info["version"]
            or binding.get("location_type", info["kind"]) != info["kind"]):
        raise StructuredQueryError("INVALID_ARTIFACT_LOCATION", "Supply coordinates for this file version.")
