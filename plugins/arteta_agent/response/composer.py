from typing import Iterable, Optional

from ..trace import format_trace_block


def compose_final_response(
    content: str,
    artifacts: Optional[Iterable[str]] = None,
    trace=None,
) -> str:
    output = str(content or "")
    for marker in list(artifacts or []):
        if marker and marker not in output:
            output = "{0}\n{1}".format(output.strip(), marker).strip()
    return output


def compose_trace_response(trace) -> str:
    return format_trace_block(trace) or "[Agent Trace]\ntools: none"


def compose_current_information_unavailable_response() -> str:
    return "这次实时数据没取到，比分和近况先不乱报。"
