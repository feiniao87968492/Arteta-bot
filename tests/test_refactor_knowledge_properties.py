import ast
import subprocess
import tempfile
from pathlib import Path

from hypothesis import given, strategies as st


ROOT = Path(__file__).resolve().parents[1]
KNOWLEDGE_PATH = ROOT / "plugins" / "arteta_knowledge.py"


def load_knowledge(source=None):
    namespace = {"__file__": str(KNOWLEDGE_PATH), "__name__": "isolated_knowledge"}
    exec(compile(source or KNOWLEDGE_PATH.read_text(encoding="utf-8"), str(KNOWLEDGE_PATH), "exec"), namespace)
    return namespace


BASELINE_SOURCE = subprocess.check_output(
    ["git", "show", "f6da0d7:plugins/arteta_knowledge.py"], cwd=str(ROOT),
).decode("utf-8")


@given(
    documents=st.dictionaries(
        st.text(alphabet="abcdef中文", min_size=1, max_size=12),
        st.text(alphabet="abc中文 \n#", max_size=500),
        min_size=1, max_size=12,
    ),
    topic=st.text(alphabet="abc中文", max_size=8),
    max_chars=st.integers(-10, 1000),
)
def test_cached_knowledge_is_differentially_equivalent(documents, topic, max_chars):
    before = load_knowledge(BASELINE_SOURCE)
    after = load_knowledge()
    for namespace in (before, after):
        namespace["_file_cache"].update({name + ".md": text for name, text in documents.items()})
        namespace["_cache_loaded"] = True
    assert after["query_knowledge"](topic, max_chars) == before["query_knowledge"](topic, max_chars)
    assert after["query_knowledge"](topic, max_chars) == before["query_knowledge"](topic, max_chars)


@given(first=st.text(alphabet="abc中文", min_size=1), second=st.text(alphabet="abc中文", min_size=1))
def test_weekly_cache_invalidation_refreshes_file_contents(first, second):
    namespace = load_knowledge()
    with tempfile.TemporaryDirectory(prefix="arteta-knowledge-property-") as directory:
        namespace["KNOWLEDGE_BASE_DIR"] = directory
        path = Path(directory) / "sample.md"
        path.write_text("topic " + first, encoding="utf-8")
        assert namespace["query_knowledge"]("topic") == "[知识来源：sample.md]\ntopic " + first
        path.write_text("topic " + second, encoding="utf-8")
        namespace["clear_cache"]()
        assert namespace["query_knowledge"]("topic") == "[知识来源：sample.md]\ntopic " + second


def test_all_runtime_python_sources_parse_as_python38():
    roots = [ROOT / "plugins", ROOT / "dashboard" / "api", ROOT / "deploy", ROOT / "tools"]
    sources = [ROOT / "bot.py"] + [path for root in roots for path in root.rglob("*.py")]
    for path in sources:
        ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path), feature_version=(3, 8))
