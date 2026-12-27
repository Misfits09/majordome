"""``code_search``: the definition, wherever it is in the repository, and what else comes close."""

from __future__ import annotations

import asyncio
import pathlib
from typing import Any

import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.tools.registry import ToolRegistry
from api.bootstrap.code_search import register_code_search
from api.services import code_index

from tests.support.local_git_driver import LocalShellDriver


def _repository(tmp_path: pathlib.Path, files: dict[str, str]) -> ToolRegistry:
    for name, content in files.items():
        path = tmp_path / "ws" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    driver = LocalShellDriver(tmp_path / "ws", tmp_path / "shim")
    return ToolRegistry(driver=driver, session_id="s")  # type: ignore[arg-type]


async def _search(registry: ToolRegistry, query: str, **arguments: Any) -> str:
    return await registry.call_tool("code_search", {"query": query, **arguments})


# Many files before the target, each mentioning it, more than the index ever held.
LARGE = {f"app/m{n:03}.py": "import billing  # charge_card\n" for n in range(400)} | {
    "app/zz/pay.py": "def refund(amount):\n    pass\n\n\ndef charge_card(amount):\n    pass\n",
    "app/node_modules/x/pay.js": "function charge_card() {}\n",
}


async def test_the_definition_comes_first_in_a_repository_of_any_size(
    tmp_path: pathlib.Path,
) -> None:
    out = await _search(_repository(tmp_path, LARGE), "charge_card")

    assert out.splitlines() == [
        "Definitions:",
        "/workspace/app/zz/pay.py:5:def charge_card(amount):",
    ]


@pytest.mark.parametrize(
    ("name", "source", "query"),
    [
        ("a.ts", "export const chargeCard = async (n: number) => {\n};\n", "chargeCard"),
        ("a.ts", "class Pay {\n  async chargeCard(n: number): Promise<void> {\n  }\n}\n", "chargeCard"),
        ("a.go", "func (p *Pay) chargeCard(n int) error {\n}\n", "Pay.chargeCard"),
        ("a.rs", "pub(crate) async fn charge_card(n: u32) {}\n", "fn charge_card"),
        ("a.java", "  public Receipt chargeCard(int amount) {\n  }\n", "chargeCard"),
        ("a.py", "CHARGE_LIMIT = 10\n", "CHARGE_LIMIT"),
        ("a.sql", "create table if not exists charges (id int);\n", "charges"),
        ("a.py", "def charge_the_card():\n    pass\n", "charge card"),
    ],
)  # fmt: skip
async def test_definitions_of_each_language_are_found(
    tmp_path: pathlib.Path, name: str, source: str, query: str
) -> None:
    calls = "    return chargeCard(a, {\n# charge_card CHARGE_LIMIT charges\n"

    out = await _search(_repository(tmp_path, {name: source, "z_use.txt": calls}), query)

    assert out.startswith("Definitions:\n/workspace/a.") and "z_use" not in out, out


async def test_an_exact_name_is_not_crowded_out_and_the_folder_and_filter_hold(
    tmp_path: pathlib.Path,
) -> None:
    files = {
        "api/a.py": "".join(f"def get_{n}():\n    pass\n" for n in range(30)),
        "api/z.py": "def get():\n    pass\n",
        "web/get.ts": "function get() {}\n",
    }
    registry = _repository(tmp_path, files)

    out = await _search(registry, "get", path="/workspace/api", max_results=5)
    filtered = await _search(registry, "get", file_glob="*.ts")

    assert out.splitlines()[1] == "/workspace/api/z.py:1:def get():", out
    assert "there are more" in out and "web/get.ts" not in out
    assert filtered.splitlines()[1:] == ["/workspace/web/get.ts:1:function get() {}"], filtered


class _Embeddings:
    """A model that knows one subject: text about money is close to a question about payment."""

    def __init__(self) -> None:
        self.texts: list[str] = []

    async def __call__(self, text: str, model: str = "") -> list[float]:
        self.texts.append(text)
        money = any(word in text.lower() for word in ("invoice", "payment", "money"))
        return [1.0, 0.0] if money else [0.0, 1.0]


async def _indexed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]
) -> tuple[ToolRegistry, _Embeddings]:
    embed = _Embeddings()
    monkeypatch.setattr(code_index, "compute_embedding", embed)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-invented-for-this-test")
    registry = _repository(tmp_path, files)
    register_code_search(registry, registry._driver)
    current_execution_ctx.set(
        ExecutionContext(session_id="s", event_queue=asyncio.Queue(), parent_model="m")
    )
    return registry, embed


MONEY = {
    "pay.py": "x = 1\n\n\ndef bill(user):\n    send_invoice(user)\n",
    "text.py": "def slug(title):\n    return title.lower()\n",
    **{f"logo{n}.svg": "<svg/>\n" for n in range(5)},
}


async def test_a_question_without_a_definition_adds_what_is_close_in_meaning(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, _ = await _indexed(tmp_path, monkeypatch, MONEY)

    out = await _search(registry, "where is payment taken")
    elsewhere = await _search(registry, "where is payment taken", file_glob="text.py")

    assert "semantic index of 2 of 2 source files under /workspace" in out, out
    assert "- /workspace/pay.py:1 " in out and "text.py" not in out, out
    assert "Close in meaning" not in elsewhere, elsewhere


async def test_the_index_follows_the_files_as_they_change(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, embed = await _indexed(tmp_path, monkeypatch, MONEY)
    await _search(registry, "where is payment taken")
    embed.texts.clear()

    await _search(registry, "where is payment taken")
    unchanged = list(embed.texts)
    (tmp_path / "ws" / "refunds.py").write_text("# money back\n")
    out = await _search(registry, "where is payment taken")

    assert unchanged == ["where is payment taken"], "only the question is embedded again"
    assert "refunds.py" in out, out
    assert "# money back" in embed.texts and MONEY["text.py"].strip() not in embed.texts


async def test_without_an_embedding_provider_nothing_is_guessed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "MISTRAL_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    registry = _repository(tmp_path, MONEY)
    register_code_search(registry, registry._driver)

    out = await _search(registry, "where is payment taken")

    assert "Close in meaning" not in out and "No definition" in out, out


SAME_NAME = {
    "pay.py": (
        "class Pay:\n"
        "    def charge(self):\n"
        "        return 1\n"
        "\n"
        "    def all(self):\n"
        "        return self.charge()\n"
        "\n"
        "class Card(Pay):\n"
        "    def charge(self):\n"
        "        return super().charge()\n"
    ),
    "refund.py": "class Refund:\n    def charge(self):\n        return self.charge()\n",
    "use.py": (
        "from pay import Pay\n"
        "from refund import Refund\n"
        "\n"
        "def run(payment: Pay, anything):\n"
        "    payment.charge()\n"
        "    Refund().charge()\n"
        "    anything.charge()\n"
        "    getattr(payment, 'charge')\n"
    ),
}


async def test_the_uses_of_a_method_are_told_apart_from_the_same_name_elsewhere(
    tmp_path: pathlib.Path,
) -> None:
    out = await _search(_repository(tmp_path, SAME_NAME), "Pay.charge", references=True)

    found: dict[str, list[str]] = {}
    for section in out.split("\n\n"):
        title, *lines = section.splitlines()
        found[title.split()[0]] = [
            line.split(": ")[0].removeprefix("/workspace/") for line in lines
        ]
    assert found == {
        "Of": ["pay.py:2", "pay.py:6", "pay.py:9", "pay.py:10", "use.py:5"],
        "Receiver": ["use.py:7"],
        "Same": ["refund.py:2", "refund.py:3", "use.py:6"],
        "Matched": ["use.py:8"],
    }, out


@pytest.mark.parametrize(
    ("asked", "use"),
    [
        ("Payment.charge", "class Visa(CardPayment):\n    def pay(self):\n        self.charge()\n"),
        ("Visa.charge", "def run(payment: Payment):\n    payment.charge()\n"),
    ],
)
@pytest.mark.parametrize("base", ["Payment", "Payment[int]"])
async def test_a_use_behind_a_class_that_was_not_read_is_to_be_checked(
    tmp_path: pathlib.Path, asked: str, use: str, base: str
) -> None:
    files = {
        "pay.py": "class Payment:\n    def charge(self):\n        pass\n",
        # Never names the method, so it is not among the files read for it.
        "card.py": f"class CardPayment({base}):\n    pass\n",
        "visa.py": "class Visa(CardPayment):\n    def refund(self):\n        pass\n" + use
        if asked == "Visa.charge"
        else use,
    }

    out = await _search(_repository(tmp_path, files), asked, references=True)

    unsure = next((s for s in out.split("\n\n") if s.startswith("Receiver")), "")
    called = "payment.charge()" if asked == "Visa.charge" else "self.charge()"
    assert called in unsure, out


@pytest.mark.parametrize(
    "call",
    [
        "chargeCard(items, async () => {\n  return 1;\n});\n",
        "  chargeCard(items, function (error) {\n  });\n",
        "chargeCard(items, {\n  retry: true,\n});\n",
    ],
)
async def test_a_call_that_opens_a_block_is_not_a_definition(
    tmp_path: pathlib.Path, call: str
) -> None:
    out = await _search(_repository(tmp_path, {"a.ts": call}), "chargeCard")

    assert out.startswith("No definition") and "a.ts:1:" in out, out


async def test_references_are_bounded_and_say_so(tmp_path: pathlib.Path) -> None:
    registry = _repository(tmp_path, {"a.ts": "total();\n" * 50})

    out = await _search(registry, "total", references=True, max_results=10)

    assert out.count("a.ts:") == 10 and "there are more" in out, out


async def test_a_search_of_one_file_names_it(tmp_path: pathlib.Path) -> None:
    registry = _repository(tmp_path, SAME_NAME)

    found = await _search(registry, "Refund", path="/workspace/refund.py")
    uses = await _search(registry, "charge", path="/workspace/refund.py", references=True)

    assert "/workspace/refund.py:1:class Refund:" in found, found
    assert "/workspace/refund.py:3: return self.charge()  [Refund]" in uses, uses
