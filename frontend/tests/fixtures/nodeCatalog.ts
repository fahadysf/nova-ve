import type { NodeCatalog } from '$lib/types';

export const emptyNodeCatalog: NodeCatalog = {
  templates: [],
  icon_options: [],
  create_fields: [],
  edit_fields: [],
  runtime_editability: { always: [], stopped_only: [], immutable: [] },
};
