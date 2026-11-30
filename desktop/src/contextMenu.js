"use strict";

/**
 * Build an Electron Menu template for right-click context menus.
 *
 * Returns an empty array when there are no relevant actions (non-editable
 * target with no selected text).
 */
function buildContextMenuTemplate(params = {}) {
  const editFlags = params.editFlags || {};
  const hasSelection = typeof params.selectionText === "string" && params.selectionText.length > 0;

  if (params.isEditable) {
    return [
      { label: "Cut", role: "cut", enabled: Boolean(editFlags.canCut) },
      { label: "Copy", role: "copy", enabled: Boolean(editFlags.canCopy) },
      { label: "Paste", role: "paste", enabled: Boolean(editFlags.canPaste) },
      { type: "separator" },
      { label: "Select All", role: "selectAll", enabled: editFlags.canSelectAll !== false },
    ];
  }

  if (hasSelection) {
    return [
      { label: "Copy", role: "copy", enabled: editFlags.canCopy !== false },
      { label: "Select All", role: "selectAll", enabled: editFlags.canSelectAll !== false },
    ];
  }

  return [];
}

module.exports = { buildContextMenuTemplate };
