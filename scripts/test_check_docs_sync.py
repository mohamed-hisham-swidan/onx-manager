"""Offline regression fixtures for the docs-only PR gate."""

import runpy
import tempfile
import unittest
from pathlib import Path

CHECKER = runpy.run_path(str(Path(__file__).with_name("check-docs-sync")))


class DocsSyncTest(unittest.TestCase):
    def check(self, source: str) -> list[str]:
        docs = {
            "README.md": source,
            "docs/Guide Name.md": (
                "# Repeat!\n## Repeat\nHeading with `code`\n---\n<a id='exactID'></a>\n"
            ),
        }
        tracked = set(docs) | {"script.sh"}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "script.sh").write_text("one\ntwo\nthree\n", encoding="utf-8")
            return list(CHECKER["check_links"](root, tracked, docs))

    def test_paths_anchors_references_and_intentional_exclusions(self) -> None:
        source = """[a](docs/Guide%20Name.md#repeat-1)
[b](<docs/Guide Name.md#heading-with-code> "title")
[ID](docs/Guide%20Name.md#exactID)
[root](/docs/Guide%20Name.md#repeat)
[![nested image](script.sh)](docs/Guide%20Name.md)
[script][source] and [source][] and [source]
[source]: script.sh#L1-L3
<a href="docs/Guide%20Name.md#repeat">HTML link</a>
[remote](https://example.invalid/missing#unknown)
`[not a link](not-tracked.md)`
~~~md
[ignored](not-tracked.md)
~~~
"""
        self.assertEqual(self.check(source), [])

    def test_failures_include_line_and_reason(self) -> None:
        source = """[case](docs/guide%20Name.md)
[missing](lost.md)
[anchor](docs/Guide%20Name.md#repeat-2)
[bad range](script.sh#L2-L4)
[unresolved][missing-ref]
`../.onx/notes.md`
"""
        errors = self.check(source)
        for number, message in enumerate((
            "case-sensitive", "not tracked", "unknown anchor", "invalid line range",
            "undefined reference", "local-only path",
        ), 1):
            self.assertTrue(
                any(f"README.md:{number}:" in error and message in error for error in errors)
            )
        self.assertEqual(len(errors), 6)

    def test_duplicate_heading_suffix_does_not_reuse_existing_slug(self) -> None:
        doc = CHECKER["markdown"]("# Heading\n# Heading-1\n# Heading\n# Heading\n")
        self.assertEqual(doc.anchors, {"heading", "heading-1", "heading-2", "heading-3"})

    def test_linked_image_checks_its_source_separately(self) -> None:
        errors = self.check("[![missing](lost.png)](docs/Guide%20Name.md)\n")
        self.assertEqual(len(errors), 1)
        self.assertIn("README.md:1: 'lost.png': target is not tracked", errors[0])

    def test_adr_parity_catches_missing_duplicate_and_changed_metadata(self) -> None:
        index = CHECKER["ADR_INDEX"]
        docs = {
            "docs/README.md": "[Decisions](decisions/README.md)",
            "docs/architecture/ARCHITECTURE.md": "[Decisions](../decisions/README.md)",
        }
        rows = []
        for number in range(1, 24):
            ident = f"{number:04}"
            file = f"{ident}-decision.md"
            docs[f"docs/decisions/{file}"] = (
                f"# ADR-{ident}: Title\n**Status:** Accepted\n**Date:** 2026-07-22\n"
            )
            rows.append(f"| {ident} | [Title]({file}) | 2026-07-22 | Accepted |")
        docs[index] = "\n".join(rows)
        self.assertEqual(list(CHECKER["check_adrs"](docs)), [])
        for changed, expected in (
            (rows[1:], "sequential"),
            ([rows[0], *rows], "sequential"),
            ([rows[0].replace("Title", "Different"), *rows[1:]], "does not match"),
            ([rows[0].replace("Accepted", "Rejected"), *rows[1:]], "does not match"),
        ):
            with self.subTest(expected=expected, first=changed[0]):
                docs[index] = "\n".join(changed)
                errors = list(CHECKER["check_adrs"](docs))
                self.assertTrue(any(expected in error for error in errors), errors)
        docs[index] = "\n".join([*rows, "[Extra](0001-decision.md)"])
        self.assertTrue(any("exactly once" in error for error in CHECKER["check_adrs"](docs)))


if __name__ == "__main__":
    unittest.main()
