import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import contextMenuModule from "../contextMenu.js";

const { buildContextMenuTemplate } = contextMenuModule;
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC_DIR = path.resolve(__dirname, "..");

test("buildContextMenuTemplate provides Cut, Copy, Paste, and Select All for editable fields", () => {
  const template = buildContextMenuTemplate({
    isEditable: true,
    selectionText: "hello",
    editFlags: { canCut: true, canCopy: true, canPaste: true, canSelectAll: true },
  });

  assert.deepEqual(
    template.map((item) => item.role || item.type),
    ["cut", "copy", "paste", "separator", "selectAll"],
  );
  assert.equal(template[0].enabled, true);
  assert.equal(template[1].enabled, true);
  assert.equal(template[2].enabled, true);
  assert.equal(template[4].enabled, true);
});

test("buildContextMenuTemplate respects editFlags on empty editable fields", () => {
  const template = buildContextMenuTemplate({
    isEditable: true,
    selectionText: "",
    editFlags: { canCut: false, canCopy: false, canPaste: true, canSelectAll: false },
  });

  assert.equal(template[0].enabled, false);
  assert.equal(template[1].enabled, false);
  assert.equal(template[2].enabled, true);
  assert.equal(template[4].enabled, false);
});

test("buildContextMenuTemplate provides Copy and Select All when text is selected", () => {
  const template = buildContextMenuTemplate({
    isEditable: false,
    selectionText: "server logs",
    editFlags: { canCopy: true, canSelectAll: true },
  });

  assert.deepEqual(
    template.map((item) => item.role),
    ["copy", "selectAll"],
  );
});

test("buildContextMenuTemplate returns empty list for non-editable empty target", () => {
  assert.deepEqual(buildContextMenuTemplate({ isEditable: false, selectionText: "" }), []);
});

test("main.js registers context-menu listener using buildContextMenuTemplate", () => {
  const mainJs = fs.readFileSync(path.join(SRC_DIR, "main.js"), "utf8");
  assert.match(mainJs, /webContents\.on\("context-menu"/);
  assert.match(mainJs, /buildContextMenuTemplate/);
});
