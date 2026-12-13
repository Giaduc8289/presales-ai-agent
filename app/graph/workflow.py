import os
from contextlib import contextmanager
from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.postgres import PostgresSaver
from langfuse.callback import CallbackHandler
from dotenv import load_dotenv

from app.graph.state import PresalesGraphState
from app.graph.nodes import (
    parse_rfp_node,
    extract_requirements_node,
    map_reqs_to_workers,
    analyze_gap_worker,
    quality_gate_node,
    human_review_node,
    calculate_pricing_node,
    sizing_estimation_node,
    solution_proposal_node,
)

load_dotenv()
CONN_STR = os.getenv("LANGGRAPH_CHECKPOINT_DB")


def build_presales_workflow():
    builder = StateGraph(PresalesGraphState)

    builder.add_node("parse_rfp", parse_rfp_node)
    builder.add_node("extract_requirements", extract_requirements_node)
    builder.add_node("analyze_gap_worker", analyze_gap_worker)
    builder.add_node("sizing_estimation", sizing_estimation_node)
    builder.add_node("quality_gate", quality_gate_node)
    builder.add_node("human_review", human_review_node)
    builder.add_node("calculate_pricing", calculate_pricing_node)
    builder.add_node("write_proposal", solution_proposal_node)

    builder.add_edge(START, "parse_rfp")
    builder.add_edge("parse_rfp", "extract_requirements")
    builder.add_edge("extract_requirements", "sizing_estimation")
    builder.add_conditional_edges(
        "extract_requirements",
        map_reqs_to_workers,
        ["analyze_gap_worker"],
    )
    builder.add_edge(["analyze_gap_worker", "sizing_estimation"], "quality_gate")
    builder.add_edge("quality_gate", "human_review")
    builder.add_edge("human_review", "calculate_pricing")
    builder.add_edge("calculate_pricing", "write_proposal")
    builder.add_edge("write_proposal", END)

    return builder


@contextmanager
def get_compiled_graph():
    """
    Mở kết nối PostgresSaver để lưu trạng thái Checkpoint bền vững
    và cấu hình ngắt (interrupt_before) tại node human_review.
    """
    builder = build_presales_workflow()
    with PostgresSaver.from_conn_string(CONN_STR) as checkpointer:
        graph = builder.compile(
            checkpointer=checkpointer,
            interrupt_before=["human_review"],
        )
        yield graph


def get_langfuse_handler(session_id: str) -> CallbackHandler:
    """Tạo CallbackHandler để đẩy toàn bộ trace của gói thầu lên Langfuse (localhost:3000)."""
    return CallbackHandler(
        public_key=os.getenv("LANGFUSE_PUBLIC_KEY"),
        secret_key=os.getenv("LANGFUSE_SECRET_KEY"),
        host=os.getenv("LANGFUSE_HOST", "http://localhost:3000"),
        session_id=session_id,
    )