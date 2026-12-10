"""Code graph for Go, TypeScript, JavaScript and Kotlin (tree-sitter), and Python files with a byte-order mark.
Each sample has known calls, imports and tests; impact() must find the callers and tests the risk class relies on."""
import uuid

import pytest

from weave.knowledge import codegraph

GO = {
    "internal/charge/charge.go": "package charge\n\ntype Charge struct{ Amount int }\n\n"
                                 "func (c *Charge) Valid() bool { return c.Amount > 0 && positive(c.Amount) }\n\n"
                                 "func positive(n int) bool { return n > 0 }\n",
    "internal/charge/charge_test.go": "package charge\n\nimport \"testing\"\n\n"
                                      "func TestValid(t *testing.T) { c := Charge{Amount: 1}; c.Valid() }\n",
    "cmd/api/main.go": "package main\n\nimport (\n\t\"fmt\"\n\t\"github.com/rw/payments-api/internal/charge\"\n)\n\n"
                       "func handle(c *charge.Charge) { fmt.Println(c.Valid()) }\n",
}
TS = {
    "src/api/cart.ts": "export async function fetchCart(id: string) { return request(`/carts/${id}`); }\n"
                       "function request(url: string) { return fetch(url); }\n",
    "src/hooks/useCart.ts": "import { fetchCart } from \"../api/cart\";\n"
                            "export const useCart = (id: string) => fetchCart(id);\n",
    "src/components/Cart.tsx": "import { useCart } from \"@/hooks/useCart\";\n"
                               "export class CartView { render() { return useCart(\"1\"); } }\n",
    "src/api/cart.test.ts": "import { fetchCart } from \"./cart\";\n"
                            "describe(\"cart\", () => { it(\"loads\", async () => { await fetchCart(\"1\"); }); });\n",
}
KT = {
    "app/src/main/kotlin/com/rw/cart/CartApi.kt": "package com.rw.cart\n\nclass CartApi { fun fetch(): List<String> = listOf() }\n",
    "app/src/main/kotlin/com/rw/cart/ui/CartViewModel.kt": "package com.rw.cart.ui\n\nimport com.rw.cart.CartApi\n\n"
                                                           "class CartViewModel(private val api: CartApi) {\n"
                                                           "    fun load() = api.fetch()\n}\n",
    "app/src/test/kotlin/com/rw/cart/CartApiTest.kt": "package com.rw.cart\n\nclass CartApiTest {\n"
                                                      "    fun fetches() { CartApi().fetch() }\n}\n",
}


def graph(files):
    nodes, edges = codegraph._extract(sorted(files.items()))
    return {n[0]: n for n in nodes}, set(edges)


def stored(files):
    cid = "lang-" + uuid.uuid4().hex[:8]
    nodes, edges = codegraph._extract(sorted(files.items()))
    codegraph._store(cid, "a" * 40, nodes, edges)
    return cid


# ---- Go -------------------------------------------------------------------------------------------------------------

def test_go_definitions_carry_kind_and_receiver():
    nodes, _ = graph(GO)
    assert nodes["go:internal/charge/charge.go::Charge"][1] == "class"
    valid = nodes["go:internal/charge/charge.go::Charge.Valid"]
    assert valid[1:5] == ("method", "Valid", "internal/charge/charge.go", 5)
    assert nodes["go:internal/charge/charge.go::positive"][1] == "function"
    assert nodes["go:internal/charge/charge_test.go::TestValid"][1] == "test"


def test_go_calls_imports_and_tests_are_edges():
    _, edges = graph(GO)
    valid = "go:internal/charge/charge.go::Charge.Valid"
    assert (valid, "go:internal/charge/charge.go::positive", "calls") in edges
    assert ("go:cmd/api/main.go::handle", valid, "calls") in edges
    assert (valid, "go:internal/charge/charge_test.go::TestValid", "tested_by") in edges
    assert ("file:cmd/api/main.go", "mod:go:internal/charge", "imports") in edges  # module path suffix -> directory
    assert not any(e[1] == "mod:go:fmt" for e in edges)  # the standard library is not in the repo


def test_go_impact_finds_the_caller_and_the_test():
    cid = stored(GO)
    imp = codegraph.impact(cid, ["go:internal/charge/charge.go::Charge.Valid"])
    assert imp == {"files": ["internal/charge/charge.go"], "callers": ["cmd/api/main.go"],
                   "tests": ["internal/charge/charge_test.go"]}


# ---- TypeScript / JavaScript ----------------------------------------------------------------------------------------

def test_ts_arrow_functions_classes_and_methods_are_definitions():
    nodes, _ = graph(TS)
    assert nodes["ts:src/hooks/useCart.ts::useCart"][1] == "function"
    assert nodes["tsx:src/components/Cart.tsx::CartView"][1] == "class"
    assert nodes["tsx:src/components/Cart.tsx::CartView.render"][1:3] == ("method", "render")


def test_ts_relative_and_alias_imports_resolve_and_describe_blocks_count_as_tests():
    _, edges = graph(TS)
    assert ("file:src/hooks/useCart.ts", "mod:js:src/api/cart", "imports") in edges
    assert ("file:src/components/Cart.tsx", "mod:js:src/hooks/useCart", "imports") in edges  # "@/" = src/
    assert ("ts:src/api/cart.ts::fetchCart", "ts:src/api/cart.test.ts::(tests)", "tested_by") in edges
    assert ("ts:src/api/cart.ts::fetchCart", "ts:src/api/cart.ts::request", "calls") in edges


def test_ts_impact_finds_importers_and_tests():
    cid = stored(TS)
    imp = codegraph.impact(cid, ["ts:src/api/cart.ts::fetchCart"])
    assert imp == {"files": ["src/api/cart.ts"], "callers": ["src/hooks/useCart.ts"], "tests": ["src/api/cart.test.ts"]}


def test_index_files_answer_directory_imports():
    nodes, edges = graph({"src/cart/index.ts": "export function total() { return 1; }\n",
                          "src/app.ts": "import { total } from \"./cart\";\nexport const run = () => total();\n"})
    assert "mod:js:src/cart" in nodes and ("file:src/app.ts", "mod:js:src/cart", "imports") in edges


# ---- Kotlin ---------------------------------------------------------------------------------------------------------

def test_kotlin_imports_calls_and_tests():
    nodes, edges = graph(KT)
    api = "app/src/main/kotlin/com/rw/cart/CartApi.kt"
    vm = "app/src/main/kotlin/com/rw/cart/ui/CartViewModel.kt"
    assert nodes[f"kt:{api}::CartApi.fetch"][1] == "method"
    assert (f"file:{vm}", "mod:kt:com.rw.cart.CartApi", "imports") in edges
    assert (f"kt:{vm}::CartViewModel.load", f"kt:{api}::CartApi.fetch", "calls") in edges
    assert nodes["kt:app/src/test/kotlin/com/rw/cart/CartApiTest.kt::CartApiTest.fetches"][1] == "test"
    imp = codegraph.impact(stored(KT), [f"kt:{api}::CartApi"])
    assert imp["callers"] == [vm] and imp["tests"] == ["app/src/test/kotlin/com/rw/cart/CartApiTest.kt"]


# ---- shared rules ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path,expected", [
    ("src/api/cart.test.ts", True), ("src/Cart.spec.tsx", True), ("src/__tests__/cart.ts", True),
    ("app/src/test/kotlin/A.kt", True), ("CartApiTest.kt", True), ("x_test.go", True), ("tests/test_a.py", True),
    ("src/api/cart.ts", False), ("src/testing.ts", False),
])
def test_test_file_detection(path, expected):
    assert codegraph._is_test(path) is expected


def test_byte_order_mark_does_not_hide_a_file():
    bom = chr(0xFEFF)
    nodes, _ = graph({"app/oidc.py": bom + "def discovery():\n    return {}\n",
                      "src/a.ts": bom + "export function a() { return 1; }\n",
                      "a.go": bom + "package a\n\nfunc A() {}\n"})
    assert {"py:app/oidc.py::discovery", "ts:src/a.ts::a", "go:a.go::A"} <= set(nodes)


def test_vue_files_keep_the_declaration_pass():
    nodes, _ = graph({"src/App.vue": "<script>\nexport function setup() {}\n</script>\n"})
    assert "vue:src/App.vue::setup" in nodes
