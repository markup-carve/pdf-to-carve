"""Run the shipped workspace script against a small stand-in for the browser."""

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from pdf_to_carve.model import Document
from pdf_to_carve.review import write_correction_workspace

NODE = shutil.which("node")
BROWSER = """
const elements = {};
const element = id => elements[id] ??= {textContent: '', value: '', addEventListener() {}};
element('config').textContent = CONFIG;
globalThis.document = {getElementById: element, querySelector: s => element(s.slice(1))};
const store = new Map();
globalThis.confirm = () => true;
globalThis.localStorage = {
  getItem: key => store.get(key) ?? null,
  removeItem: key => { if (FAILS) throw new Error('blocked'); store.delete(key); },
  setItem: (key, value) => { if (FAILS) throw new Error('quota'); store.set(key, value); },
};
const report = [];
const record = () => report.push([element('status').textContent, store.size]);
"""
ACTIONS = """
record();
element('block-json').value = JSON.stringify({type: 'paragraph', content: []});
element('accept').onclick(); record();
element('clear').onclick(); record();
console.log(JSON.stringify(report));
"""


@pytest.mark.skipif(NODE is None, reason="needs Node.js")
@pytest.mark.parametrize(
    ("fails", "expected"),
    [
        (False, [["", 0], ["Block accepted and autosaved", 1], ["Saved session cleared", 0]]),
        (
            True,
            [
                ["", 0],
                ["Browser storage unavailable; export JSON to save", 0],
                ["Browser storage unavailable; the saved session could not be cleared", 0],
            ],
        ),
    ],
)
def test_status_says_what_the_browser_stored(
    tmp_path: Path, fails: bool, expected: list[list[Any]]
) -> None:
    document = Document.from_json(
        {
            "version": 1,
            "blocks": [{"type": "paragraph", "content": [{"type": "text", "text": "Original"}]}],
            "provenance": [{"block": 0, "page": 1}],
        }
    )
    page = tmp_path / "workspace.html"
    write_correction_workspace(page, document=document, input_name="a.pdf")
    config, script = re.findall(
        r"<script[^>]*>(.*?)</script>", page.read_text(encoding="utf-8"), re.S
    )
    browser = BROWSER.replace("CONFIG", json.dumps(config)).replace("FAILS", json.dumps(fails))
    program = tmp_path / "run.js"
    program.write_text(browser + script + ACTIONS, encoding="utf-8")
    result = subprocess.run(
        [str(NODE), str(program)], capture_output=True, text=True, encoding="utf-8", check=False
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == expected
