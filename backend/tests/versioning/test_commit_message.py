import pytest

from app.modules.versioning.domain.commit_message import suggest_message


@pytest.mark.parametrize(
    ("action", "addons", "configs", "runtime", "expected"),
    [
        ("added", ["WorldEdit-7.3.6-SNAPSHOT"], [], False, "Add WorldEdit"),
        ("removed", ["Veinminer-mc1.21.1"], [], False, "Remove Veinminer"),
        ("modified", ["LuckPerms+build.4"], [], False, "Update LuckPerms"),
        ("added", ["WorldEdit", "Chunky"], [], False, "Add WorldEdit, Chunky"),
        ("added", ["A", "B", "C"], [], False, "Add 3 plugins"),
        ("modified", [], ["server.properties"], False, "Edit server.properties"),
        ("modified", [], ["purpur.yml"], False, "Edit purpur.yml"),
        ("modified", [], ["plugins/Chunky/config.yml"], False, "Edit Chunky config"),
        ("modified", [], ["config/veinminer.toml"], False, "Edit Veinminer config"),
        (
            "added",
            [],
            ["server.properties", "purpur.yml"],
            False,
            "Edit server.properties, purpur.yml",
        ),
        ("added", [], ["a", "b", "c"], False, "Edit 3 config files"),
        (
            "added",
            ["WorldEdit"],
            ["server.properties"],
            False,
            "Add WorldEdit & edit server.properties",
        ),
        ("modified", ["A", "B"], ["a", "b", "c"], False, "Update 2 plugins & edit 3 configs"),
        ("modified", [], [], True, "Upgrade to Purpur 1.21.11"),
        ("modified", ["A", "B", "C"], [], True, "Upgrade to Purpur 1.21.11 & update 3 plugins"),
    ],
)
def test_suggestions(action, addons, configs, runtime, expected):
    diff = {
        "mods": {action: [{"filename": f"plugins/{name}.jar"} for name in addons]},
        "configs": {action: configs},
        "version_changed": runtime,
        "target_version": "Purpur 1.21.11",
    }
    assert suggest_message(diff, ["onx-jars.lock.json"]) == expected


def test_miscellaneous_and_long_suggestions():
    assert suggest_message({}, []) is None
    assert suggest_message({}, ["one", "two"]) == "Update 2 files"
    assert suggest_message({}, ["folder/icon.png"]) == "Update icon.png"
    message = suggest_message({}, ["a\nb" * 100])
    assert message and len(message) <= 80 and "\n" not in message
    items = [{"filename": f"mods/{name}.jar"} for name in "abc"]
    assert suggest_message({"mods": {"removed": items}}, ["lock"]) == "Remove 3 mods"
