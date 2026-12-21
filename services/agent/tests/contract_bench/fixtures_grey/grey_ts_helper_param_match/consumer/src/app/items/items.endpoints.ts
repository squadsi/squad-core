export const ITEM_UPDATE = '/api/items/{id}';

export function withItemId(path: string, id: string): string {
  return path.replace('{id}', encodeURIComponent(id));
}
