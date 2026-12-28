"""Offline frame reading, cell evidence lineage, HTML reports, and authorized Python transform MCP tools."""

from __future__ import annotations

from typing import Any, Callable

from metrickite.compiler.query import OrderClause, dump_order
from metrickite.errors import SemanticEngineError
from metrickite.mcp_server.state import MCPWorkspaceState
from metrickite.runtime.answer_delivery import render_number_answer, render_number_table
from metrickite.runtime.delivery import frame_payload
from metrickite.runtime.engine import METRICKITE_VERSION
from metrickite.runtime.evidence import cell_evidence, evidence_gaps
from metrickite.runtime.evidence_report import export_evidence_report
from metrickite.runtime.frame_delivery import render_frame_delivery
from metrickite.runtime.frame_reader import read_frame
from metrickite.runtime.python_transform import run_authorized_transform
from metrickite.runtime.session import SessionStore


def register_evidence_tools(tool: Callable[..., Any], state: MCPWorkspaceState) -> None:
    @tool(annotations={"readOnlyHint": True})
    def inspect_session(session_id: str, frame_id: str | None = None) -> dict[str, Any]:
        """List saved frames or inspect a frame's frozen SQL, metric definitions, and truncation flags offline."""
        try:
            store = SessionStore(state.sessions_dir, create=False)
            if frame_id is None:
                frames = store.list_frames(session_id)
                return {
                    "ok": True,
                    "session_id": session_id,
                    "frame_count": len(frames),
                    "frames": [
                        {
                            "frame_id": f["frame_id"],
                            "operation": f["operation"],
                            "catalog_version": f["catalog_version"],
                            "execution_source": f.get("execution_source", "unknown"),
                            "evidence_id": f.get("evidence_id"),
                            "data_version": f.get("data_version", "unknown"),
                            "evidence_complete": not evidence_gaps(f),
                            "frame_complete": f.get("frame_complete"),
                            "limit_truncated": f.get("limit_truncated"),
                            "row_count": f["row_count"],
                            "executed_at": f["executed_at"],
                            "parent_frame_ids": f.get("parent_frame_ids", []),
                        }
                        for f in frames
                    ],
                }
            df, meta = store.load_frame(session_id, frame_id, preserve_decimal=True)
            return frame_payload(df, meta)
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (OSError, ValueError, TypeError):
            return {
                "ok": False,
                "code": "FRAME_READ_FAILED",
                "message": "Could not read the saved frame and its metadata.",
            }

    @tool(annotations={"readOnlyHint": True})
    def get_frame(
        session_id: str,
        frame_id: str,
        columns: list[str] | None = None,
        filters: list[dict[str, Any]] | None = None,
        order_by: list[OrderClause] | None = None,
        cursor: str | None = None,
        page_size: int | None = None,
        delivery_mode: str = "preview",
        format: str = "raw",
        amount_columns: list[str] | None = None,
        store_id: str | None = None,
    ) -> dict[str, Any]:
        """Read a saved Parquet frame in the current session store, even offline/standby.

        Pass the returned store_id to reject a workspace switch to another store.
        Use preview (50 rows), page with page_size, full, or export to a local CSV file.
        For next_cursor repeat the same selection and pass it as cursor. Filters use
        {field, op, value} (=, !=, in, <, <=, >, >=). Sort with {field, direction, nulls}
        before projection. Raw decimals are strings. Display formats selected amount_columns
        to two decimals. selection_complete covers the requested rows, result_complete the
        original query. Cite the returned citation in user-facing answers.
        """
        try:
            return read_frame(
                SessionStore(state.sessions_dir, create=False),
                session_id,
                frame_id,
                columns=columns,
                filters=filters,
                order_by=dump_order(order_by),
                cursor=cursor,
                page_size=page_size,
                delivery_mode=delivery_mode,
                format=format,
                amount_columns=amount_columns,
                store_id=store_id,
            )
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (OSError, ValueError, TypeError, OverflowError):
            return {
                "ok": False,
                "code": "FRAME_READ_FAILED",
                "message": "Could not read the saved frame and its metadata.",
            }

    @tool(annotations={"readOnlyHint": True})
    def export_cell_evidence(
        session_id: str,
        frame_id: str,
        rows: list[int] | None = None,
    ) -> dict[str, Any]:
        """Export an offline HTML lineage report for saved cells.

        Pass zero-based saved row ordinals in rows, or omit rows for the full saved frame.
        render_number_delivery links verified numbers to this report's matching cell anchors.
        The report is local and includes query definitions, SQL and values.
        """
        try:
            return export_evidence_report(
                SessionStore(state.sessions_dir, create=False), session_id, frame_id, rows,
            )
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (OSError, ValueError, TypeError):
            return {"ok": False, "code": "EVIDENCE_REPORT_FAILED", "message": "Could not export cell evidence."}

    @tool(annotations={"readOnlyHint": True})
    def deliver_frame_numbers(
        session_id: str,
        frame_id: str,
        rows: list[int],
        numbers: list[dict[str, Any]],
        template: str,
        mode: str = "strict",
        output_format: str = "text",
    ) -> dict[str, Any]:
        """Generate an HTML evidence report and clickable answer numbers in one mandatory delivery step.

        Use rows for zero-based saved row ordinals. Each number needs token, row, column and
        optional display_format (amount, percent, signed_amount, signed_percent). Prefer
        display_format over model-written display_value. Raw values and cell evidence IDs are
        resolved by MetricKite. Text tokens must be unique ASCII braced placeholders such as
        {amount_1}; never reuse {n}. Include every displayed cell in rows. The returned text
        already contains the HTML report link and data citation. Return it unchanged.
        """
        try:
            return render_frame_delivery(
                SessionStore(state.sessions_dir, create=False),
                session_id=session_id,
                frame_id=frame_id,
                rows=rows,
                numbers=numbers,
                template=template,
                mode=mode,
                output_format=output_format,
            )
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (OSError, ValueError, TypeError):
            return {"ok": False, "code": "FRAME_DELIVERY_FAILED", "message": "Could not deliver saved frame numbers."}

    @tool(annotations={"readOnlyHint": True})
    def render_number_delivery(
        numbers: list[dict[str, Any]],
        template: str,
        mode: str = "normal",
        output_format: str = "text",
    ) -> dict[str, Any]:
        """Render a structured number manifest as text or table with adjacent source warnings.

        Call export_cell_evidence first to turn verified cell values into Markdown evidence links.
        Each number needs token, raw_value/display_value, source, evidence_id, session_id,
        frame_id, row_coordinate (zero-based saved row) and column for verification and linking.
        """
        try:
            if output_format not in {"text", "table"}:
                return {
                    "ok": False,
                    "code": "INVALID_OUTPUT_FORMAT",
                    "message": "Use text or table output format.",
                }
            renderer = render_number_answer if output_format == "text" else render_number_table
            return renderer(
                numbers,
                template=template,
                mode=mode,
                store=SessionStore(state.sessions_dir, create=False),
            )
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (TypeError, ValueError):
            return {"ok": False, "code": "DELIVERY_RENDER_FAILED", "message": "Could not render number delivery."}

    @tool(annotations={"destructiveHint": True})
    def run_python_transform(
        session_id: str,
        inputs: list[dict[str, Any]],
        code: str,
        params: dict[str, Any] | None = None,
        authorization: str = "",
        output_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Run an explicitly authorized local Python transform over complete saved frames.

        Each input needs {alias, session_id, frame_id, delivery_mode="full"}. Inputs are reloaded and
        hash-verified before execution. Code must assign a non-empty pandas DataFrame named result.
        Authorization must be exactly local-python. Outputs are saved as python_transform evidence.
        """
        return run_authorized_transform(
            state.sessions_dir,
            session_id=session_id,
            inputs=inputs,
            code=code,
            params=params,
            authorization=authorization,
            output_session_id=output_session_id,
            engine_version=METRICKITE_VERSION,
        )

    @tool(annotations={"readOnlyHint": True})
    def get_cell_evidence(
        session_id: str,
        frame_id: str,
        evidence_id: str,
        row: int,
        column: str,
    ) -> dict[str, Any]:
        """Read one saved cell by its stable saved-row coordinate and verify cell evidence id."""
        try:
            store = SessionStore(state.sessions_dir, create=False)
            df, meta = store.load_frame(session_id, frame_id, preserve_decimal=True)
            if not evidence_id.startswith("ev_") or len(evidence_id) != 35:
                return {"ok": False, "code": "INVALID_EVIDENCE_ID", "message": "Evidence id is invalid."}
            if row < 0 or row >= len(df) or column not in df.columns:
                return {
                    "ok": False,
                    "code": "EVIDENCE_CELL_NOT_FOUND",
                    "message": "Saved row or column does not exist.",
                    "received": {"row": row, "column": column},
                }
            cell = cell_evidence(meta, df, row, column)
            if evidence_id != cell["cell_evidence_id"]:
                return {
                    "ok": False,
                    "code": "EVIDENCE_ID_MISMATCH",
                    "message": "Evidence id does not match this saved cell.",
                    "received": evidence_id,
                }
            return {"ok": True, **cell}
        except SemanticEngineError as exc:
            return exc.to_dict()
        except (OSError, ValueError, TypeError):
            return {"ok": False, "code": "EVIDENCE_READ_FAILED", "message": "Could not read cell evidence."}
