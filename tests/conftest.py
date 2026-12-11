import os
import tempfile

# Must happen before any weave import: config reads WEAVE_HOME once.
os.environ["WEAVE_HOME"] = tempfile.mkdtemp(prefix="weave-test-")
os.environ["WEAVE_KEYS"] = tempfile.mkdtemp(prefix="weave-test-keys-")
os.environ["WEAVE_RAG"] = "0"  # no real models in WEAVE tests; tests/rag inject their own WeaveKnowledge
# The scripted FakeModel speaks the classic loop's JSON actions; the deep-loop tests switch runtime themselves.
os.environ["WEAVE_AGENT_RUNTIME"] = "classic"

import pytest  # noqa: E402

from weave import demo  # noqa: E402
from weave.cell import cells  # noqa: E402


@pytest.fixture(scope="session")
def cell():
    demo.init(force=True)
    return cells.get("k8s-linux")
