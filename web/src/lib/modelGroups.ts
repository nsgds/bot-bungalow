import type { ModelOption } from "./api";

export interface EndpointGroup {
  id: string;
  name: string;
  options: ModelOption[];
}

/* Models grouped by endpoint, in the listing's order: a picker's optgroups. */
export function endpointGroups(options: readonly ModelOption[]): EndpointGroup[] {
  const groups: EndpointGroup[] = [];
  for (const option of options) {
    let group = groups.find((entry) => entry.id === option.endpoint_id);
    if (group === undefined) {
      group = { id: option.endpoint_id, name: option.endpoint_name, options: [] };
      groups.push(group);
    }
    group.options.push(option);
  }
  return groups;
}
